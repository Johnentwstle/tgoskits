//! Inspect the board's firmware after mounting the root filesystem.
use alloc::vec::Vec;

use ax_std::{
    StdResult,
    fs::File,
    io::{Error, Read},
};
use intel_ax210::{firmware, gen3::ScanMode};

fn read_image(path: &str, limit: u64) -> StdResult<Vec<u8>> {
    let mut file = File::open(path)?;
    let metadata = file.metadata()?;
    if !metadata.is_file() || metadata.len() > limit {
        return Err(Error::InvalidInput.into());
    }
    let len = metadata.len() as usize;
    let mut data = Vec::new();
    data.try_reserve_exact(len).map_err(|_| Error::NoMemory)?;
    data.resize(len, 0);
    file.read_exact(&mut data)?;
    Ok(data)
}

pub(super) fn check_files() -> Option<ax_driver::net::TakenNetDevice> {
    let ucode = match read_image("/lib/firmware/iwlwifi-ty-a0-gf-a0-72.ucode", 4 << 20) {
        Ok(data) => data,
        Err(err) => {
            log::warn!("AX210 ucode read failed: {err}");
            return None;
        }
    };
    let pnvm = match read_image("/lib/firmware/iwlwifi-ty-a0-gf-a0.pnvm", 1 << 20) {
        Ok(data) => data,
        Err(err) => {
            log::warn!("AX210 PNVM read failed: {err}");
            return None;
        }
    };
    match firmware::runtime(&ucode).and_then(|image| Ok((image, firmware::candidates(&pnvm)?))) {
        Ok((image, candidates)) => {
            let target = ax_hal::boot::bootargs()
                .unwrap_or("")
                .split_ascii_whitespace()
                .find_map(|arg| {
                    let (name, ssid) = arg.split_once('=')?;
                    let mode = match name {
                        "ax210.scan" => ScanMode::Passive,
                        "ax210.join" => ScanMode::Associate,
                        "ax210.monitor" => ScanMode::Monitor,
                        _ => return None,
                    };
                    Some((ssid.as_bytes(), mode))
                });
            #[cfg(feature = "se3588-wifi")]
            let target = target.or_else(|| {
                option_env!("STARRY_WIFI_SSID")
                    .filter(|s| !s.is_empty())
                    .map(|s| (s.as_bytes(), ScanMode::Station))
            });
            log::info!(
                "AX210 firmware files: 72.{:08x} sections={:?} PNVM candidates={}",
                image.build,
                image.sections.each_ref().map(|group| group.blocks().len()),
                candidates
            );
            use ax_driver::net::ax210::Startup;
            let startup = match target {
                Some((ssid, mode)) => Startup::Scan(ssid, mode),
                None if cfg!(feature = "se3588-wifi") => Startup::Idle,
                None => Startup::Diagnostic,
            };
            // SAFETY: This board diagnostic runs before userspace, using the
            // board administrator's firmware on the trusted system partition.
            match unsafe {
                ax_driver::net::ax210::check_loader(
                    ucode.into_boxed_slice(),
                    pnvm.into_boxed_slice(),
                    startup,
                    bind_scan,
                    ax_net::seed_wifi_entropy,
                )
            } {
                Ok((report, device)) => {
                    log::info!(
                        "AX210 ALIVE verified: PNVM blocks={} status={:#x} NVM={:#x} profiles={} \
                         DMA {}",
                        report.blocks,
                        report.pnvm_status,
                        report.version,
                        report.profiles,
                        if device.is_some() && report.scan.is_some() {
                            "active"
                        } else {
                            "stopped"
                        }
                    );
                    if let Some(scan) = report.scan {
                        if let Some(count) = scan.monitor_beacons {
                            log::info!(
                                "AX210 listener: target_beacons={count} channel={} tx_queue=false",
                                scan.channel.unwrap_or(0)
                            );
                        }
                        log::info!(
                            "AX210 passive scan: channels={} frames={} target_channel={} \
                             interrupts={} bound={} psk_ccmp={} queue={} aid={} m1={} \
                             boot_entropy={} handshake={}",
                            scan.channels,
                            scan.frames,
                            scan.channel.unwrap_or(0),
                            scan.interrupts,
                            scan.bound,
                            scan.psk_ccmp,
                            scan.queue.unwrap_or(0),
                            scan.aid.unwrap_or(0),
                            scan.received_m1,
                            ax_hal::boot::boot_entropy().is_some(),
                            scan.handshake
                        );
                    }
                    device
                }
                Err(err) => {
                    log::warn!("AX210 startup failed: {err:?}");
                    None
                }
            }
        }
        Err(err) => {
            log::warn!("AX210 firmware files rejected: {err}");
            None
        }
    }
}

use alloc::{boxed::Box, sync::Arc};
use core::time::Duration;

use ax_driver::probe::OnProbeError;
use ax_hal::irq::{self, IrqAffinity, IrqRequest, IrqReturn, ShareMode};
use ax_runtime::task::{
    sched::CpuSet,
    sync::irq::{IrqWaitCell, IrqWorkerWaiter},
    thread::current::{current_thread_handle, set_current_thread_affinity},
};
use intel_ax210::gen3::{ScanInterrupt, ScanWait};

mod lan;
struct Binding {
    lan: Option<lan::Lan>,
    handle: Option<irq::IrqHandle>,
    previous: Option<CpuSet>,
    event: Arc<IrqWaitCell>,
    waiter: IrqWorkerWaiter,
    deadline: Option<Duration>,
}

impl Drop for Binding {
    fn drop(&mut self) {
        if let Some(handle) = self.handle.take()
            && let Err(err) = irq::free_irq(handle)
        {
            log::error!("AX210 IRQ release failed: {err:?}");
        }
        if let Some(previous) = self.previous.take()
            && let Err(err) = set_current_thread_affinity(previous)
        {
            log::error!("AX210 affinity restore failed: {err:?}");
        }
    }
}

impl ScanWait for Binding {
    fn progress(&mut self, tx: u8, received: usize, accepted: usize) {
        log::info!("AX210 data: tx={tx:#x} protected={received} accepted={accepted}");
    }
    fn begin_check(&mut self, local: [u8; 6], seed: u64) -> Option<Vec<u8>> {
        log::info!("AX210 M4 acknowledged, starting DHCP");
        self.lan.insert(lan::Lan::new(local, seed)).step(None)
    }
    fn check_frame(&mut self, frame: Vec<u8>) -> Option<Vec<u8>> {
        self.lan.as_mut()?.step(Some(frame))
    }
    fn verified(&self) -> bool {
        self.lan.as_ref().is_some_and(lan::Lan::verified)
    }

    fn poll_wait(&mut self, irq: &ScanInterrupt) -> core::task::Poll<bool> {
        irq.arm();
        let now = ax_hal::time::monotonic_time();
        let end = *self.deadline.get_or_insert(now + Duration::from_secs(5));
        core::task::Poll::Ready(
            end > now && matches!(self.waiter.wait_timeout(&self.event, end - now), Ok(false)),
        )
    }
}

fn bind_scan(
    binding: ax_driver::BindingIrq,
    line: Arc<ScanInterrupt>,
) -> Result<Box<dyn ScanWait>, OnProbeError> {
    let id = ax_runtime::irq::resolve_binding_irq(binding)
        .map_err(|e| OnProbeError::other(alloc::format!("AX210 IRQ resolve: {e:?}")))?;
    let current = current_thread_handle().map_err(|_| OnProbeError::other("AX210 no worker"))?;
    let previous = current
        .affinity()
        .map_err(|_| OnProbeError::other("AX210 no affinity"))?;
    let cpu = previous
        .iter()
        .next()
        .ok_or_else(|| OnProbeError::other("AX210 no CPU"))?;
    let mut fixed = CpuSet::empty(ax_hal::cpu_num());
    if !fixed.insert(cpu) {
        return Err(OnProbeError::other("AX210 invalid CPU"));
    }
    let event = Arc::new(IrqWaitCell::new());
    let mut lease = Binding {
        lan: None,
        handle: None,
        previous: None,
        event: event.clone(),
        waiter: IrqWorkerWaiter::new(current.wake_handle()),
        deadline: None,
    };
    set_current_thread_affinity(fixed)
        .map_err(|e| OnProbeError::other(alloc::format!("AX210 pin worker: {e:?}")))?;
    lease.previous = Some(previous);
    let request = IrqRequest::new(move |_| {
        if !line.handle() {
            return IrqReturn::Unhandled;
        }
        let _ = event.notify();
        IrqReturn::Handled
    })
    .hard_handler()
    .affinity(IrqAffinity::Fixed(irq::CpuId(cpu.as_usize())))
    .share_mode(ShareMode::Shared);
    lease.handle = Some(
        irq::request_irq(id, request)
            .map_err(|e| OnProbeError::other(alloc::format!("AX210 IRQ bind: {e:?}")))?,
    );
    log::info!("AX210 RX IRQ bound: {id:?} CPU={}", cpu.as_usize());
    Ok(Box::new(lease))
}
