# Cato KVM vSocket Installer

Deploy a single Cato vSocket on Ubuntu using KVM and libvirt. After you configure the host interfaces and site details, `./kvm-vsocket.py create` sets up missing networks, copies the vendor disk, builds the first-boot seed ISO and starts the VM with autostart enabled.

[Prerequisites](#before-you-start) · [Quick start](#quick-start) · [Configuration](#configuration) · [Commands](#commands) · [Troubleshooting](#troubleshooting) · [Teardown](#teardown)

**Using IBM Cloud VPC?** Start with the [deployment guide](docs/ibm-cloud.md) to review nested virtualization support and network requirements. The [lab results](docs/ibm-cloud-lab.md) cover one tested deployment.

This community installer is unofficial and unsupported by Cato Networks. See the [official Cato KVM deployment guide](https://knowledge.catonetworks.com/docs/configuring-a-kvm-vsocket-site) for vendor guidance.

## Before you start

| You need | Check |
| --- | --- |
| Ubuntu host | x86-64 with KVM, system libvirt (`qemu:///system`) and a user with `sudo` access. The installer was tested on Ubuntu 26.04. |
| Guest capacity | At least 2 vCPUs on a Haswell-class or newer CPU, 4 GiB RAM and 8 GiB of disk capacity. Leave resources for Ubuntu. |
| Virtualization | Support for `pc-q35-8.0` and OVMF firmware. If Ubuntu is a VM, verify nested KVM is available. |
| Networking | Separate WAN and LAN interfaces, Internet access and DNS through WAN1, and an upstream network that supports your LAN forwarding design. |
| Cato image and site | An unused standalone QCOW2 from Cato and a **vSocket KVM** site in the Cato Management Application (CMA). Have the site serial available. |

### Install dependencies

On Ubuntu 26.04, install the host tools, including [virt-install](https://packages.ubuntu.com/en/resolute/virt-install).

```bash
sudo apt update
sudo apt install libvirt-daemon-system libvirt-clients qemu-system-x86 qemu-utils \
  virt-install ovmf swtpm swtpm-tools genisoimage python3-yaml iproute2 netplan.io
sudo virt-host-validate qemu
```

Resolve any failures affecting KVM acceleration before deploying. Run the installer as your regular user. It requests `sudo` when needed.

## Quick start

### 1. Identify the WAN and LAN interfaces

Copy the project directory to Ubuntu and open a terminal in that directory. Check the interface names, addresses and routes on this host.

```bash
ip -br link
ip -br address
ip -4 route show
```

Identify the WAN uplink and a separate LAN port. Check which interface carries your SSH session. The [template](config.example.yaml) uses the following example layout.

```text
vSocket WAN1 ── kvmwan1 ── NAT via ens3 ── Internet / Cato Cloud
        LAN1 ── kvmlan1 ── ens4 ────────── LAN
        MGMT ── kvmmgmt ────────────────── Ubuntu host (optional)
        WAN2 ── separate NAT network ───── second uplink (optional)
```

### 2. Configure the site

The installer reads `config.yaml` beside [kvm-vsocket.py](kvm-vsocket.py). This command creates a private copy only if the file is missing.

```bash
chmod +x kvm-vsocket.py
test -e config.yaml || install -m 600 config.example.yaml config.yaml
```

> [!IMPORTANT]
> Edit only your local `config.yaml`. In a Git checkout, run `git ls-files -- config.yaml` before entering the serial. If it prints a filename, the file is still tracked. Keep the serial, seed ISO and console logs private.

Open `config.yaml` in your editor and review these fields before first boot.

| Field | What to enter |
| --- | --- |
| `image_source` | Absolute path to the unused vendor QCOW2 |
| `serial` | Quoted CMA site serial, including dashes, in place of `null` |
| `interfaces.wan1.host.uplink_nic` | Ubuntu interface with Internet access |
| `interfaces.lan1.host.bridge_port` | Dedicated LAN interface |
| `interfaces.lan1.bridge.expected_host_ipv4` | Ubuntu's LAN bridge address with prefix, such as `192.168.200.19/26` |
| `seed_network.LAN1` | For a static guest address, enable the [LAN1 example](#static-lan1) and match it to CMA |

Check the [network ranges](#network-interfaces) against your environment. Remove the optional `mgmt` block if you do not need a management interface.

### 3. Preview the deployment

```bash
./kvm-vsocket.py create --show-commands
```

Review the selected NICs, bridge names, IP ranges and disk paths. This prints a plan without running the commands. To validate the networks and inspect the generated VM XML before first boot, use the [staged workflow](#optional-network-provisioning).

### 4. Deploy

> [!WARNING]
> If the LAN bridge is missing, the installer may apply Netplan across the host. Arrange recovery console access first. If the LAN port carries SSH or custom routes, configure the bridge manually and verify connectivity before continuing.

```bash
./kvm-vsocket.py create
```

### 5. Verify your deployment

```bash
./kvm-vsocket.py status
./kvm-vsocket.py check-network
./kvm-vsocket.py network-show
```

- [ ] **Host:** SSH still works, the LAN bridge has the expected address and its physical port has no global IP.
- [ ] **VM:** `status` reports a running VM with autostart enabled. `check-network` passes for each configured interface.
- [ ] **Management:** If MGMT is enabled, match its MAC to the DHCP lease on the management network in `network-show`. Open the Socket WebUI from Ubuntu.
- [ ] **CMA:** The site shows **Connected**. WebUI access alone cannot confirm registration.
- [ ] **LAN:** A peer can reach LAN1, and the vSocket can reach the gateway and peers. Pings establish IP reachability. Identifying the forwarding path requires additional checks.
- [ ] **Before cutover:** Verify application traffic through Cato Cloud and the return path. Repeat network checks after a controlled reboot and DHCP renewal.

To follow the serial console, run `./kvm-vsocket.py -console`. Press **Ctrl+C** to stop following the log.

## Configuration

### Network interfaces

The installer attaches NICs in the order below, skipping omitted optional interfaces.

| Role | Required | Network behavior |
| --- | --- | --- |
| `wan1` | Yes | Libvirt NAT through the WAN uplink, with DHCP for the guest |
| `lan1` | Yes | Linux bridge with a dedicated host port |
| `mgmt` | No | Isolated libvirt network with DHCP for host access |
| `wan2` | No | Additional NAT network with its own bridge, subnet and uplink |

For NAT and MGMT, `bridge.host_ipv4` belongs to Ubuntu. Choose a `libvirt.dhcp_pool` inside that subnet that excludes the bridge IP. Keep managed subnets separate from each other, the LAN and other routed networks.

For LAN1, `bridge.expected_host_ipv4` belongs to Ubuntu on the bridge. Assign the guest a different address. Keep the guest address off Ubuntu.

### Static LAN1

The generic template leaves `seed_network` commented out. Omit it to use the appliance defaults. To configure LAN1 at first boot, enable this top-level block and adapt the example values.

```yaml
seed_network:
  LAN1:
    addressing_type: Static
    address: 192.168.200.20
    netmask: 255.255.255.192
```

For this example, set **Native Range** to `192.168.200.0/26` and **Local IP** to `192.168.200.20` under **Site Configuration → Networks** in CMA. Static LAN1 needs no gateway or DNS for bootstrap. Static WAN1 also requires `default_gw` and `primary_dns`. You can optionally set `secondary_dns`.

### VM and first boot

The [vSocket reads the seed only on first boot](https://knowledge.catonetworks.com/docs/configuring-a-kvm-vsocket-site). Editing YAML later does not reconfigure an existing appliance. To repeat bootstrap, start from a fresh copy of the unused vendor image.

The installer uses `virt-install` with the tested settings from **Step 3, Option B**. Preserve these settings when investigating `no_cloudinit_data`.

| Component | Tested configuration |
| --- | --- |
| VM | `pc-q35-8.0`, host-passthrough CPU, 2 vCPUs, 4096 MiB RAM |
| OVMF | `/usr/share/OVMF/OVMF_CODE_4M.fd` with `/usr/share/OVMF/OVMF_VARS_4M.fd` as the NVRAM template |
| Storage and NICs | Fresh QCOW2 copy, VirtIO disk and NICs, automatically assigned MAC addresses |
| Seed | TOML `user-data` with the CMA serial on a `cidata` ISO, attached as a read-only raw SATA CD-ROM at `sdc` |

### Optional network provisioning

Use this sequence **before** `create` if you want to inspect the networks and domain XML first. Run one command at a time. The same Netplan precautions apply.

| Command | Effect |
| --- | --- |
| `./kvm-vsocket.py network-create` | Makes real network changes. Reuses compatible networks and bridges or provisions missing ones. |
| `./kvm-vsocket.py check-network` | Checks links, bridge membership, addresses, applicable LAN routes and libvirt definitions. |
| `./kvm-vsocket.py create --dry-run` | Requires existing networks. Creates temporary media and a transient libvirt pool, then prints VM XML without starting the guest. |

Review the results, then return to [Deploy](#4-deploy).

<details>
<summary>What the installer checks and changes on Ubuntu</summary>

- For a missing LAN bridge without an existing Netplan definition, the installer writes a dedicated Netplan file and waits for carrier and forwarding. It refuses to move a port with a default route or unexpected addresses.
- Reused NAT and isolated networks must match the configured IPv4 bridge address, prefix and single DHCP range.
- The installer checks a static guest LAN1 address against host IPv4 addresses. With `expected_host_ipv4`, it checks the main-table connected route and conflicting more-specific routes. With both addresses set, it checks the effective route to the guest and the preferred source when reported. Review policy routing separately.
- Visible DHCP clients that might manage the LAN port trigger warnings. Detection is best effort. The installer leaves clients running and rejects a global address on the bridge member.
- New rollback records include the original global IPv4 addresses and prefixes on the port. A mismatch retains the record for investigation. Legacy records only tracked whether IPv4 was present.

</details>

## Commands

Run `./kvm-vsocket.py --help` for all options. If you use `--config PATH`, use the same file for every command, including teardown.

| Command | Purpose |
| --- | --- |
| `create` | Provision networks, prepare media and start the VM |
| `status` | Show VM state and autostart |
| `-console` or `--console` | Follow the serial log when logging is enabled |
| `network-create` | Provision networks without starting the VM |
| `network-status` | Show network state, autostart and ownership records |
| `check-network` | Validate the configured links and networks |
| `network-show` | Inspect routes, neighbors, forwarding settings, bridge ports, DHCP leases and VM NICs |
| `network-destroy` | Remove installer-managed networks after releasing attachments |
| `destroy` | Remove the managed VM, working media and installer-managed networks |

## Troubleshooting

Start with `./kvm-vsocket.py check-network` and `./kvm-vsocket.py network-show`. Review diagnostic output for private network details before sharing it.

| Symptom | What to check |
| --- | --- |
| WebUI reports `no_cloudinit_data` | Compare the [first-boot settings](#vm-and-first-boot) with the generated XML. Check for an unused disk image and the seed at `sdc`. |
| VM boots but CMA stays disconnected | Check WAN1 addressing, Internet access, DNS and the site serial. Inspect the serial console. |
| LAN1 has the wrong address | Match the [seed settings](#static-lan1) to the CMA Native Range and Local IP. |
| LAN port is down or missing | Verify the NIC name, carrier, bridge membership and existing Netplan configuration. |
| Ubuntu cannot reach the gateway | Check `ip -br address` for duplicate IPs and `ip -4 route get <gateway>` for the interface and source. |
| LAN port regains a DHCP address | Identify the independent DHCP client and its service. Preserve WAN DHCP and SSH access. |
| Ubuntu reaches the gateway but the guest cannot | Inspect ARP neighbors, the bridge forwarding database and upstream policies. On IBM Cloud, check [LAN VNI settings](docs/ibm-cloud.md#lan-vni-settings). |
| ICMP redirects appear | Compare routes, proxy ARP, forwarding and captures on the LAN tap and physical port. |
| Console log already exists | Archive the old log or set a fresh `console_log.log_name`, such as `"{vm_name}-console.log"`. |
| Teardown stops | Inspect dependent VMs, edited Netplan files and retained ownership records before retrying. |

## Teardown

> [!WARNING]
> `destroy` discards the working disk, seed ISO, UEFI variables and TPM state. Check `network-status` and confirm no other VM uses the media under `<storage_dir>/<name>-<uuid>/`. Keep the original `name` and `storage_dir` so the installer can find its records.

Preview the plan first.

```bash
./kvm-vsocket.py destroy --show-commands
```

When ready to remove the deployment, run `./kvm-vsocket.py destroy`. If the VM ignores graceful shutdown, `destroy --force` powers it off.

The installer keeps the original QCOW2 and reused networks. It checks dependencies before removing its own networks and LAN bridge. If it removes a managed Netplan file, it reapplies the remaining configuration. Verify addresses, routes, DNS and remote access afterward. Manage the CMA site separately.

## Local tests

Run from the repository root with PyYAML installed. Tests use temporary files and mocked host commands. The XPath test also needs `xmllint` and skips when it is unavailable.

```bash
python3 -B -m unittest discover -s tests -v
```

## Author and license

Gustavo Albuquerque · [Apache License 2.0](LICENSE)
