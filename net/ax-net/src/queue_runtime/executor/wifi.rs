use alloc::{boxed::Box, sync::Arc};
use core::sync::atomic::Ordering;

use rd_net::{NetError, NetRearmResult, WifiControlProgress, WifiTransaction};

use super::{
    super::{LOST, NO_CHANGE, RESTORED, WifiControlQueue, WifiControlRequest},
    QueueGroupExecutor,
};

pub(in crate::queue_runtime) struct WifiExecutorSlot {
    pub(in crate::queue_runtime) group_index: usize,
    pub(in crate::queue_runtime) control: Box<dyn rd_net::WifiControl>,
    pub(in crate::queue_runtime) queue: Arc<WifiControlQueue>,
    pub(in crate::queue_runtime) active: Option<ActiveWifiRequest>,
}

pub(in crate::queue_runtime) struct ActiveWifiRequest {
    request: Request,
    wait: WifiWait,
}

enum Request {
    Manual(WifiControlRequest),
    Reconnect {
        profile: WifiTransaction,
        attempt: u8,
    },
}

impl Request {
    fn stop(&self) {
        if let Self::Manual(request) = self {
            request.completion.complete(Err(NetError::Stopped));
        }
    }
}

impl ActiveWifiRequest {
    fn reconnect(profile: WifiTransaction, attempt: u8, now: u64) -> Option<Self> {
        if attempt >= 6 || !profile.needs_connect_entropy() {
            return None;
        }
        Some(Self {
            request: Request::Reconnect { profile, attempt },
            wait: WifiWait::Backoff {
                deadline_nanos: now.saturating_add(1_000_000_000u64 << attempt),
            },
        })
    }
}

enum WifiWait {
    Backoff {
        deadline_nanos: u64,
    },
    Ready,
    Interrupt {
        irq_generation: u64,
        owner_poll_generation: u64,
    },
    InterruptUntil {
        irq_generation: u64,
        owner_poll_generation: u64,
        deadline_nanos: u64,
    },
    Deadline {
        deadline_nanos: u64,
    },
}

pub(super) fn process_wifi_requests(
    groups: &mut [QueueGroupExecutor],
    wifi: &mut [WifiExecutorSlot],
) -> bool {
    let mut handled = false;
    for slot in wifi {
        let now_nanos = ax_hal::time::monotonic_time_nanos();
        let group = &mut groups[slot.group_index];
        if group.shared.is_disabled() {
            if slot.active.is_some() || slot.queue.has_pending() {
                slot.cancel_active();
            }
            continue;
        }
        if let Some(active) = slot.active.take() {
            if matches!(active.request, Request::Reconnect { .. }) && slot.queue.has_pending() {
                // A manual operation supersedes the old profile even during
                // an in-flight scan. The owner is the only hardware caller.
                if !matches!(active.wait, WifiWait::Backoff { .. }) {
                    let result = run_wifi_step(group, || {
                        slot.control.cancel()?;
                        Ok(WifiControlProgress::Complete)
                    });
                    if result.is_err() {
                        group.shared.disable();
                        slot.queue.stop();
                        continue;
                    }
                    group.shared.schedule_task();
                }
            } else {
                if !active.wait.is_ready(group, now_nanos) {
                    slot.active = Some(active);
                    continue;
                }
                handled = true;
                if matches!(active.wait, WifiWait::Backoff { .. }) {
                    start_wifi_request(slot, group, active.request, now_nanos);
                } else {
                    let progress = run_wifi_step(group, || slot.control.advance(now_nanos));
                    finish_wifi_step(slot, group, active.request, progress);
                }
                continue;
            }
        }
        if let Some(request) = slot.queue.try_pop() {
            handled = true;
            start_wifi_request(slot, group, Request::Manual(request), now_nanos);
        }
    }
    handled
}

fn start_wifi_request(
    slot: &mut WifiExecutorSlot,
    group: &mut QueueGroupExecutor,
    request: Request,
    now_nanos: u64,
) {
    let progress = run_wifi_step(group, || {
        let mut fresh;
        let transaction = match &request {
            Request::Manual(request) => &request.transaction,
            Request::Reconnect { profile, attempt } => {
                log::info!("Wi-Fi reconnect attempt {}", attempt + 1);
                fresh = profile.clone();
                fresh.provide_connect_entropy(
                    crate::next_wifi_connection_entropy().map_err(|_| NetError::Stopped)?,
                );
                &fresh
            }
        };
        slot.control.start(transaction.operation(), now_nanos)
    });
    if progress.is_ok() {
        group.shared.schedule_task();
    }
    finish_wifi_step(slot, group, request, progress);
}

fn run_wifi_step(
    group: &mut QueueGroupExecutor,
    step: impl FnOnce() -> Result<WifiControlProgress, NetError>,
) -> Result<(WifiControlProgress, bool), NetError> {
    group.group.irq_control.quiesce()?;
    let progress = step();
    let rearm = group
        .group
        .irq_control
        .rearm_and_check(ax_hal::time::monotonic_time_nanos());
    match (progress, rearm) {
        (Ok(progress), Ok(NetRearmResult::Idle)) => Ok((progress, false)),
        (Ok(progress), Ok(NetRearmResult::WorkPending(_))) => Ok((progress, true)),
        (Ok(progress), Ok(NetRearmResult::RetryAt { deadline_nanos })) => {
            group.retry_at = Some(deadline_nanos);
            Ok((progress, false))
        }
        (Err(error), Ok(_)) => Err(error),
        (_, Err(error)) => {
            group.shared.disable();
            Err(error)
        }
    }
}

fn finish_wifi_step(
    slot: &mut WifiExecutorSlot,
    group: &mut QueueGroupExecutor,
    request: Request,
    progress: Result<(WifiControlProgress, bool), NetError>,
) {
    match progress {
        Ok((WifiControlProgress::Complete, work_pending)) => {
            if work_pending {
                group.shared.schedule_task();
            }
            match request {
                Request::Manual(request) => {
                    slot.queue.link_update.store(NO_CHANGE, Ordering::Release);
                    request.completion.complete(Ok(()));
                }
                Request::Reconnect { .. } => {
                    slot.queue.link_update.store(RESTORED, Ordering::Release);
                    crate::request_poll();
                }
            }
        }
        Ok((progress, work_pending)) => {
            let wait = if work_pending {
                WifiWait::Ready
            } else {
                WifiWait::from_progress(progress, group)
            };
            slot.active = Some(ActiveWifiRequest { request, wait });
        }
        Err(error) => {
            log::error!("Wi-Fi owner transaction failed: {error:?}");
            let cancelled = slot.control.cancel();
            match request {
                Request::Manual(request) => {
                    // The submitter clears the lease for terminal link errors.
                    // A pending recovery success must not reinstall it later.
                    if matches!(error, NetError::LinkDown | NetError::DmaShutdownUnconfirmed) {
                        slot.queue.link_update.store(NO_CHANGE, Ordering::Release);
                    }
                    request.completion.complete(Err(error));
                }
                Request::Reconnect { profile, attempt } => {
                    if matches!(error, NetError::LinkDown)
                        && cancelled.is_ok()
                        && !group.shared.is_disabled()
                    {
                        slot.active = ActiveWifiRequest::reconnect(
                            profile,
                            attempt + 1,
                            ax_hal::time::monotonic_time_nanos(),
                        );
                    }
                    if slot.active.is_none() {
                        log::warn!("Wi-Fi automatic reconnect stopped");
                    }
                }
            }
        }
    }
}

impl WifiWait {
    fn from_progress(progress: WifiControlProgress, group: &QueueGroupExecutor) -> Self {
        match progress {
            WifiControlProgress::Complete => Self::Ready,
            WifiControlProgress::WaitForInterrupt => Self::Interrupt {
                irq_generation: group.shared.stats.irq.load(Ordering::Acquire),
                owner_poll_generation: group.shared.stats.poll_batches.load(Ordering::Acquire),
            },
            WifiControlProgress::WaitForInterruptUntil { deadline_nanos } => Self::InterruptUntil {
                irq_generation: group.shared.stats.irq.load(Ordering::Acquire),
                owner_poll_generation: group.shared.stats.poll_batches.load(Ordering::Acquire),
                deadline_nanos,
            },
            WifiControlProgress::RetryAt { deadline_nanos } => Self::Deadline { deadline_nanos },
        }
    }

    fn is_ready(&self, group: &QueueGroupExecutor, now_nanos: u64) -> bool {
        match self {
            Self::Ready => true,
            Self::Interrupt {
                irq_generation,
                owner_poll_generation,
            } => owner_progress_ready(
                *irq_generation,
                group.shared.stats.irq.load(Ordering::Acquire),
                *owner_poll_generation,
                group.shared.stats.poll_batches.load(Ordering::Acquire),
            ),
            Self::InterruptUntil {
                irq_generation,
                owner_poll_generation,
                deadline_nanos,
            } => {
                owner_progress_ready(
                    *irq_generation,
                    group.shared.stats.irq.load(Ordering::Acquire),
                    *owner_poll_generation,
                    group.shared.stats.poll_batches.load(Ordering::Acquire),
                ) || now_nanos >= *deadline_nanos
            }
            Self::Backoff { deadline_nanos } | Self::Deadline { deadline_nanos } => {
                now_nanos >= *deadline_nanos
            }
        }
    }

    const fn deadline(&self) -> Option<u64> {
        match self {
            Self::Backoff { deadline_nanos }
            | Self::Deadline { deadline_nanos }
            | Self::InterruptUntil { deadline_nanos, .. } => Some(*deadline_nanos),
            Self::Ready | Self::Interrupt { .. } => None,
        }
    }
}

const fn owner_progress_ready(
    irq_generation: u64,
    current_irq_generation: u64,
    owner_poll_generation: u64,
    current_owner_poll_generation: u64,
) -> bool {
    current_irq_generation != irq_generation
        || current_owner_poll_generation != owner_poll_generation
}

impl WifiExecutorSlot {
    pub(super) fn observe_link_loss(&mut self) {
        if self.active.is_none()
            && let Some(profile) = self.control.take_reconnect_request()
        {
            self.queue.link_update.store(LOST, Ordering::Release);
            crate::request_poll();
            self.active =
                ActiveWifiRequest::reconnect(profile, 0, ax_hal::time::monotonic_time_nanos());
        }
    }

    pub(super) fn has_runnable_work(&self, groups: &[QueueGroupExecutor], now_nanos: u64) -> bool {
        match &self.active {
            None => self.queue.has_pending(),
            Some(active) => {
                active.wait.is_ready(&groups[self.group_index], now_nanos)
                    || (matches!(active.request, Request::Reconnect { .. })
                        && self.queue.has_pending())
            }
        }
    }

    pub(super) fn deadline(&self) -> Option<u64> {
        self.active
            .as_ref()
            .and_then(|active| active.wait.deadline())
    }

    pub(super) fn cancel_active(&mut self) {
        if let Some(active) = self.active.take() {
            let _ = self.control.cancel();
            active.request.stop();
        }
        self.queue.stop();
    }

    pub(super) fn abandon_active(&self) {
        if let Some(active) = &self.active {
            active.request.stop();
        }
        self.queue.stop();
    }
}

#[cfg(test)]
mod tests {
    use super::owner_progress_ready;

    #[test]
    fn owner_poll_wakes_control_progress_without_another_irq() {
        assert!(owner_progress_ready(7, 7, 11, 12));
    }

    #[test]
    fn reconnect_has_bounded_backoff_and_manual_disconnect_preempts_it() {
        use core::sync::atomic::AtomicBool;

        use rd_net::{WifiControl, WifiOperation, Wpa2Pmk};

        use super::*;
        use crate::queue_runtime::WifiCommandCompletion;
        struct Radio(Arc<AtomicBool>, Option<WifiTransaction>);
        impl WifiControl for Radio {
            fn start(
                &mut self,
                op: &WifiOperation,
                _: u64,
            ) -> Result<WifiControlProgress, NetError> {
                assert!(matches!(op, WifiOperation::Disconnect));
                Ok(WifiControlProgress::Complete)
            }
            fn advance(&mut self, _: u64) -> Result<WifiControlProgress, NetError> {
                Ok(WifiControlProgress::Complete)
            }
            fn take_reconnect_request(&mut self) -> Option<WifiTransaction> {
                self.1.take()
            }
            fn cancel(&mut self) -> Result<(), NetError> {
                self.0.store(true, Ordering::Release);
                Ok(())
            }
            fn startup_transaction(&self) -> Option<WifiTransaction> {
                None
            }
        }
        let profile = WifiTransaction::connect_wpa2_pmk("test", Wpa2Pmk::new([7; 32]));
        for (attempt, seconds) in [1u64, 2, 4, 8, 16, 32].into_iter().enumerate() {
            let active = ActiveWifiRequest::reconnect(profile.clone(), attempt as u8, 10).unwrap();
            assert_eq!(active.wait.deadline(), Some(10 + seconds * 1_000_000_000));
        }
        assert!(ActiveWifiRequest::reconnect(profile.clone(), 6, 0).is_none());
        assert!(
            ActiveWifiRequest::reconnect(
                WifiTransaction::connect_wpa2_pmk_with_entropy(
                    "test",
                    Wpa2Pmk::new([7; 32]),
                    [0; 32]
                ),
                0,
                0
            )
            .is_none()
        );
        for started in [false, true] {
            let group = super::super::queue_tests::startup_executor(false, Default::default());
            group.shared.activate(false);
            let queue = Arc::new(WifiControlQueue::new());
            let completion = Arc::new(WifiCommandCompletion::new());
            let cancelled = Arc::new(AtomicBool::new(false));

            let mut slots = [WifiExecutorSlot {
                group_index: 0,
                control: Box::new(Radio(cancelled.clone(), Some(profile.clone()))),
                queue: queue.clone(),
                active: None,
            }];
            slots[0].observe_link_loss();
            assert_eq!(queue.link_update.load(Ordering::Acquire), LOST);
            let active = slots[0].active.as_mut().unwrap();
            if started {
                active.wait = WifiWait::Ready;
            }
            queue.requests.lock_irqsave().push_back(WifiControlRequest {
                transaction: WifiTransaction::disconnect(),
                completion: completion.clone(),
            });
            let mut groups = [group];
            assert!(slots[0].has_runnable_work(&groups, 0));
            assert!(process_wifi_requests(&mut groups, &mut slots));
            assert_eq!(cancelled.load(Ordering::Acquire), started);
            assert!(matches!(
                completion.result.lock_irqsave().take(),
                Some(Ok(()))
            ));
            assert_eq!(queue.link_update.load(Ordering::Acquire), NO_CHANGE);
            assert!(!slots[0].has_runnable_work(&groups, u64::MAX));
            assert_eq!(slots[0].deadline(), None);

            // A completed recovery must publish a fresh station role. A
            // terminal manual failure supersedes that unconsumed update.
            let mut recovery = ActiveWifiRequest::reconnect(profile.clone(), 0, 0).unwrap();
            recovery.wait = WifiWait::Ready;
            slots[0].active = Some(recovery);
            assert!(process_wifi_requests(&mut groups, &mut slots));
            assert_eq!(queue.link_update.load(Ordering::Acquire), RESTORED);
            let request = WifiControlRequest {
                transaction: WifiTransaction::disconnect(),
                completion: completion.clone(),
            };
            finish_wifi_step(
                &mut slots[0],
                &mut groups[0],
                Request::Manual(request),
                Err(NetError::LinkDown),
            );
            assert_eq!(queue.link_update.load(Ordering::Acquire), NO_CHANGE);
            assert!(matches!(
                completion.result.lock_irqsave().take(),
                Some(Err(NetError::LinkDown))
            ));
        }
    }
}
