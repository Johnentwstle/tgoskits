# wifi_switch — runtime Wi-Fi AP↔STA switch demo

A tiny userspace tool that drives StarryOS's wireless-extensions `ioctl` path
to switch the `wlan0` interface (aic8800 on sg2002) between **SoftAP** and
**Station** at runtime, without a reboot.

It exercises the full control-plane chain added in `feat/wifi-mode-switch`:

```
wifi_switch (SIOCSIW* + COMMIT)
  -> StarryOS socket ioctl  (kernel/src/file/wext.rs)
  -> ax_net::reconfigure_wifi
       -> rd_net::WifiControlHandle -> aic8800 WifiControl  (VIF teardown + switch)
       -> Service::reconfigure_as_{ap,sta}                  (IP / DHCP role)
```

## Build (riscv64, static musl)

Use the same cross toolchain as the other sg2002 rootfs binaries. In the
build container (`tgoskits-sg2002`):

```sh
cd /workspace/tools/sg2002-wifi
/opt/riscv64-linux-musl-cross/bin/riscv64-linux-musl-gcc \
    -static -O2 -Wall -Wextra -o wifi_switch wifi_switch.c
```

Produces a static-PIE riscv64 ELF.

## Install onto the SD card

Drop it into the StarryOS p3 rootfs at `/usr/bin/`, next to `tennis`,
`test_motor`, etc. (see `docs/sd-card-build.md`):

```sh
sudo cp wifi_switch /tmp/sdpart/usr/bin/
sudo chmod +x /tmp/sdpart/usr/bin/wifi_switch
```

## Run on the board

```sh
# Become an open SoftAP (default channel 6). This is the boot default too,
# so use it to switch BACK to AP after testing STA.
wifi_switch ap PicoClaw-Car
wifi_switch ap PicoClaw-Car 11        # explicit channel

# Join an existing network in station mode.
wifi_switch sta MyHomeWifi --pmk-stdin < /secure/network.pmk
wifi_switch off
wifi_switch sta OpenCafeWifi          # open network
```

## How to tell it worked

The boot default is SoftAP `PicoClaw-Car` on `192.168.50.1/24` with a DHCP
server leasing `192.168.50.2`. A successful switch is observable as:

1. **Kernel log** — each commit logs `wlan0: wifi mode switch complete` from
   `ax_net::reconfigure_wifi`, preceded by the aic8800 link-layer lines
   (`MM_REMOVE_IF`, then either `connected to '<ssid>'` for STA or
   `AP started, APM_START_CFM=...` for AP), and the stack role line
   (`dev N: reconfigured as STA, DHCP client enabled` /
   `... reconfigured as AP 192.168.50.1/24, DHCP server lease 192.168.50.2`).

2. **STA mode** — after `wifi_switch sta <ssid> --pmk-stdin < /secure/network.pmk`, the interface drops
   its `192.168.50.1` SoftAP address and DHCP-discovers a new one from the
   joined AP. Watch the log for `DHCP acquired address <x>`; then a client on
   that LAN can be reached (e.g. `ping`/`wget` from the board).

3. **AP mode** — after `wifi_switch ap PicoClaw-Car`, an external phone/laptop
   sees the `PicoClaw-Car` SSID again and gets `192.168.50.2` by DHCP; it can
   ping `192.168.50.1`.

4. **Round trip** — `ap -> sta -> ap` should leave you back at a working SoftAP,
   confirming repeated VIF teardown/bring-up is clean (the original goal of the
   `MM_REMOVE_IF` teardown work).

> Note: a non-zero exit with `ioctl 0x8b00 failed` means COMMIT was rejected —
> check that all of mode/ssid (and channel for AP) were staged first, and read
> the kernel log for the `reconfigure_wifi` failure reason.

## SE3588 和 WPA2 密钥输入

SE3588 的 AX210 支持 WPA2 站点模式。可不带凭据启动，等待 wlan0 注册后再连接。启动参数需要省略 ax210.join、ax210.scan 和 ax210.monitor。切换会终止当前站点，失败后可重新提交。成功表示握手完成，DHCP 另行获取地址。断开时保留 wlan0。

在主机上交叉编译并将工具放到板上。

```sh
aarch64-linux-gnu-gcc -static -O2 -Wall -Wextra -o wifi_switch wifi_switch.c
```

在板上的 StarryOS Shell 连接、查看地址和断开。

```sh
wifi_switch sta MyHomeWifi --pmk-stdin < /secure/network.pmk
ip -4 addr show dev wlan0
wifi_switch off
```

密钥文件必须为当前 SSID 对应的 32 字节二进制 PMK。旧示例把口令作为命令行参数交给内核，与当前的 iw_encode_ext 接口不匹配。可在可信主机上用以下方式从本人的热点口令生成文件。仅通过受保护的途径放到板上，按密码保管。不要写到共享 TFTP、命令参数或日志。

```sh
python3 - MyHomeWifi <<'PY'
import getpass, hashlib, os, sys
ssid = sys.argv[1].encode()
password = getpass.getpass("Wi-Fi passphrase: ").encode()
if not 1 <= len(ssid) <= 32 or not 8 <= len(password) <= 63:
    raise SystemExit("Invalid SSID or passphrase length")
with os.fdopen(os.open("network.pmk", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
    f.write(hashlib.pbkdf2_hmac("sha1", password, ssid, 4096, 32))
PY
```

### SE3588 上查看 AX210 状态和复测手动重连

在 StarryOS 中执行 `wifi_switch status`。断开时显示 `wlan0 disconnected`，关联后显示 BSSID、当前数据发送档位（kbit/s）和最近有效接收数据帧的信号强度（dBm）。无有效样本时显示 `signal=unavailable`。发送档位不能代表应用吞吐量。用 `ip -4 addr show dev wlan0` 和 `ip route show dev wlan0` 单独确认 DHCP 和路由。其他未实现站点查询的驱动可能返回不支持。

将同目录的 `station_stress.sh` 带到独占测试板，确保 `wifi_switch` 在 PATH 中，wlan0 初始断开且没有 IPv4 地址、路由或其他网络管理程序。使用无线侧独有的网关，避免其他接口通向同一网段。保持热点开启。

```sh
sh station_stress.sh MyHomeWifi /secure/network.pmk 5 0
sh station_stress.sh MyHomeWifi /secure/network.pmk 100 6
```

第三个参数是首次连接之后的重连次数，第四个参数是首次连接后持续收发的组数。每组以 0.2 秒间隔发送 1501 个 1400 字节负载的包，约五分钟。按实际发送、接收数计算丢包，整组无响应时脚本标记失败。每次连接须取得 IPv4 地址和无线默认路由，网关短测要求 3/3 应答。每次断开后等待两秒，检查地址和路由是否已清除。脚本记录内存和接口计数，若有调试接口还会记录队列统计。失败退出时尝试关闭本机无线连接，PMK 文件仍由调用者管理。
