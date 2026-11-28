# Cato KVM vSocket Installer

Deploy a Cato vSocket on an Ubuntu KVM host with a single command.

The installer prepares the guest disk and seed ISO, builds the virtual networks, starts the VM with autostart, and records every resource it creates so that `destroy` removes only what it owns.

[Quick start](#quick-start) · [Configuration](#configuration) · [Commands](#commands) · [Troubleshooting](#troubleshooting)

> [!NOTE]
> This is an unofficial community tool. It is not a Cato Networks product and is not supported by Cato. For official deployment guidance, see the [Cato KVM deployment guide](https://knowledge.catonetworks.com/docs/configuring-a-kvm-vsocket-site). The software is provided "as is" under the Apache License 2.0.

---

## What you get

| Capability | Details |
| --- | --- |
| **One-command deploy** | `create` provisions networks, stages media, and boots the VM |
| **Safe by design** | Dry-run and `--show-commands` modes preview everything before it runs |
| **Clean teardown** | Ownership records protect pre-existing networks and bridges |
| **Built-in diagnostics** | Inspect links, bridges, routes, DNS, DHCP leases, and the vSocket NICs |

| File | Purpose |
| --- | --- |
| [`kvm-vsocket.py`](kvm-vsocket.py) | Installer, network inspection, console access, and teardown |
| [`config.yaml`](config.yaml) | Host networking, VM settings, and first-boot configuration |

The script reads `config.yaml` next to itself. Use `--config /path/to/file.yaml` to choose another file.

---

## Before you start

**Host**

- x86-64 Ubuntu with working KVM and system libvirt (`qemu:///system`). Tested on Ubuntu 26.04.
- A user with `sudo` access. Run the installer as your normal user; it requests `sudo` when needed.
- QEMU support for `pc-q35-8.0` and OVMF firmware (`OVMF_CODE_4M.fd`, `OVMF_VARS_4M.fd`).
- At least 2 vCPUs, 4 GiB RAM, and 8 GiB of storage for the thin-provisioned guest disk.

**Cato**

- A fresh standalone vSocket **QCOW2** downloaded from Cato.
- A **vSocket KVM** site created in the Cato Management Application (CMA). Copy its serial number, including the dashes.
- Internet access and DNS from WAN1. For direct LAN access, the upstream network must carry Ethernet traffic for the vSocket's guest MAC through the selected host NIC.

Reference: [Cato KVM deployment guide](https://knowledge.catonetworks.com/docs/configuring-a-kvm-vsocket-site)

**Install dependencies**

```bash
sudo apt update
sudo apt install libvirt-daemon-system libvirt-clients qemu-system-x86 qemu-utils \
  virt-install ovmf swtpm swtpm-tools genisoimage python3-yaml iproute2 netplan.io
sudo virt-host-validate qemu
```

---

## Quick start

1. **Copy the files** to the Ubuntu host and make the script executable: `chmod +x kvm-vsocket.py`.
2. **Edit `config.yaml`**:
   - `image_source`: absolute path to the downloaded QCOW2
   - `serial`: the quoted CMA site serial
   - `interfaces`: your host NIC names and IP ranges (see `ip -br link` and `ip -br address`)
3. **Preview, then deploy:**

```bash
./kvm-vsocket.py create --show-commands   # print the plan, run nothing
./kvm-vsocket.py network-create           # optional: build networks first
./kvm-vsocket.py check-network            # validate links and libvirt networks
./kvm-vsocket.py create --dry-run         # validate the host and print VM XML
./kvm-vsocket.py create                   # deploy
./kvm-vsocket.py status                   # confirm VM state and autostart
./kvm-vsocket.py -console                 # follow the serial console (Ctrl+C to stop)
```

4. **Confirm** the site shows **Connected** in CMA.

> [!NOTE]
> `create` also provisions any missing networks, so `network-create` is only needed if you want to validate networking before the VM boots.

> [!TIP]
> Keep the real serial and the generated seed ISO private when sharing this repository.

---

## Configuration

### Interface roles

| Role | Required | Connectivity | Sample |
| --- | --- | --- | --- |
| `wan1` | Yes | Libvirt NAT through `host.uplink_nic`, with libvirt DHCP | `kvm-wan1` on `kvmwan1`, egress via `ens3` |
| `lan1` | Yes | Direct Layer 2 through a Linux bridge and `host.bridge_port` | `kvm-lan1` on `kvmlan1`, `ens4` as bridge port |
| `mgmt` | No | Isolated libvirt network with DHCP, for local management | `kvm-mgmt` on `kvmmgmt` |
| `wan2` | No | Same layout as WAN1 with its own network, bridge, subnet, and uplink | Omit for a single WAN |

### Addressing

- **Bridge address vs. guest address.** `bridge.host_ipv4` is Ubuntu's own address on the bridge. In the sample, `192.168.50.1/24` is the WAN1 gateway for guests. `libvirt.dhcp_pool` is the range libvirt leases to the guest.
- **LAN1 example.** `bridge.expected_host_ipv4` is the host address on the LAN bridge. The sample uses `192.168.200.19/26` for Ubuntu and `192.168.200.20/26` for the vSocket.

### LAN1 bridge ownership

Libvirt creates the bridge for NAT and isolated networks. For LAN1, libvirt attaches to a host bridge in bridge mode.

- If the bridge exists with the right port, the installer reuses it.
- If it is missing and has no Netplan definition, the installer writes a dedicated Netplan file, attaches the NIC, and waits for carrier and forwarding.
- It stops before moving a NIC that carries the host default route or has unexpected addresses.
- An existing Netplan definition can be applied separately and then reused.

References: [Libvirt network modes](https://libvirt.org/formatnetwork.html#connectivity) · [Netplan bridge configuration](https://netplan.readthedocs.io/en/latest/examples/#how-to-configure-network-bridges)

### First-boot vSocket addresses (optional)

Add a top-level `seed_network` block to write per-interface settings into the seed ISO. Each key is a vSocket interface name such as `WAN1` or `LAN1`. If you omit the block, the vSocket uses its defaults.

- **Static WAN1** needs `address`, `netmask`, `default_gw`, and `primary_dns`. `secondary_dns` is optional.
- **LAN1 bootstrap** needs only an address and netmask:

```yaml
seed_network:
  LAN1:
    addressing_type: Static
    address: 192.168.200.20
    netmask: 255.255.255.192
```

Then, in CMA under **Site Configuration → Networks**, set LAN1's **Native Range** to `192.168.200.0/26` and **Local IP** to `192.168.200.20`.

> [!IMPORTANT]
> The vSocket reads the seed only on first boot. To apply a new seed to an existing lab deployment, recreate it from a fresh image.

References: [Cato seed format](https://knowledge.catonetworks.com/docs/configuring-a-kvm-vsocket-site#step-2-create-the-cloud-init-seed-iso) · [Native Range configuration](https://knowledge.catonetworks.com/docs/configuring-sites-with-cato-sockets#configuring-the-native-range)

---

## Commands

| Command | What it does |
| --- | --- |
| `create` | Provisions missing networks, stages media, and starts the VM with autostart |
| `status` | Shows VM state and autostart setting |
| `-console` | Follows the console log with `tail -f` |
| `network-create` | Provisions the configured networks without starting the VM |
| `network-status` | Shows network state, autostart, and installer ownership records |
| `check-network` | Validates the configured host links and libvirt networks |
| `network-show` | Shows host IPs, bridge ports and VLANs, routes, DNS, libvirt definitions, DHCP leases, and vSocket NICs |
| `destroy` | Shuts down and removes the managed VM, staged media, and installer-owned networks |
| `network-destroy` | Removes installer-owned networks after VM attachments are released |

**Flags:** `--show-commands` prints the plan without running it. `create --dry-run` validates the host and prints VM XML. `--config PATH` selects a config file. `destroy --force` powers off an unresponsive VM.

During `create`, the working disk copy and read-only seed ISO are staged under `<storage_dir>/<name>-<uuid>/`. `--dry-run` uses temporary paths instead.

### Verify your deployment

- Run `network-show` to find the optional management IP: match the management NIC's generated MAC to a lease on `kvm-mgmt`.
- For LAN1 addresses from external DHCP or static config, check the DHCP server or the vSocket itself.
- To verify LAN1 beyond the host, test from a peer on the same upstream segment as the LAN host NIC. A forwarding bridge port proves the local path; the peer test proves the upstream network carries the guest's frames.

---

## Teardown

```bash
./kvm-vsocket.py destroy
```

`destroy` discards the working guest disk. It removes the VM definition, UEFI variables, TPM state, staged media, and installer-owned networks. If the installer created the LAN bridge, it also removes its Netplan file and reapplies the original host configuration.

- Ownership and dependency checks protect pre-existing networks and bridges, and block removal while another VM uses them.
- Your downloaded source image is kept for redeployment.
- The Cato site is managed separately in CMA.
- If the appliance ignores graceful shutdown, run `./kvm-vsocket.py destroy --force`.
- Use the same configuration `name` and `storage_dir`, since those locate the ownership records.

Reference: [Libvirt lifecycle commands](https://www.libvirt.org/manpages/virsh.html#undefine)

---

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| LAN bridge missing or port not forwarding | Run `network-create` and read the host setup output. Check the NIC name, carrier, bridge membership, and any existing Netplan definition. |
| Firmware reports a UEFI boot rejection | Confirm the preview uses the configured OVMF code file and matching variable-store template. A fresh deployment initializes a fresh variable store. |
| Guest boots but CMA stays disconnected | Check WAN1 DHCP or static addressing, the upstream Internet and DNS path, and the serial in your site configuration. Compare the serial log with CMA status. |
| LAN1 shows the wrong address | Check the CMA Native Range and Local IP. For a first-boot test, verify the seed settings and start from a fresh QCOW2 copy. |
| Management has no known IP | Run `network-show` and match the management NIC's MAC to a lease on `kvm-mgmt`. |
| Teardown reports a resource in use or a changed Netplan file | Inspect the reported dependency or file before retrying. The installer keeps the ownership record for recovery. |

---

## Author

Gustavo Albuquerque

## License

Licensed under the Apache License, Version 2.0. See [LICENSE](LICENSE).
