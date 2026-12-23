# Cato KVM vSocket Installer

[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
![Python 3](https://img.shields.io/badge/Python-3-3776AB?logo=python&logoColor=white)
![Ubuntu 26.04](https://img.shields.io/badge/Ubuntu-26.04-E95420?logo=ubuntu&logoColor=white)
![KVM](https://img.shields.io/badge/KVM-005A9C?logo=linux&logoColor=white)
![QEMU](https://img.shields.io/badge/QEMU-FF6600?logo=qemu&logoColor=white)
![libvirt](https://img.shields.io/badge/libvirt-445566)

Deploy a **Cato KVM vSocket** on Ubuntu with one command. The Python installer prepares the guest disk and first-boot media, configures libvirt networks and starts the VM with autostart enabled.

Developed for a nested KVM deployment on **IBM Cloud VPC**, the installer is designed for reuse on compatible Ubuntu KVM hosts. See the [IBM Cloud guide](docs/ibm-cloud.md) for platform requirements and the [lab results](docs/ibm-cloud-lab.md) for the tested configuration.

> **Community project.** This unofficial installer is unsupported by Cato Networks. Follow the [official Cato KVM deployment guide](https://knowledge.catonetworks.com/docs/configuring-a-kvm-vsocket-site) for vendor requirements.

## Contents

- [Features](#features)
- [Architecture](#architecture)
- [Prerequisites](#before-you-start)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [Network management](#network-management)
- [Commands](#commands)
- [Deployment verification](#deployment-verification)
- [Deploying on IBM Cloud](#deploying-on-ibm-cloud)
- [Troubleshooting](#troubleshooting)
- [Teardown](#teardown)
- [Tests](#tests)
- [Security notes](#security-notes)
- [Repository layout](#repository-layout)
- [Author and license](#author-and-license)

## Features

| Task | What the installer does |
| --- | --- |
| **Preview** | Print the command plan or generate domain XML before first boot |
| **Provision networks** | Reuse compatible networks and bridges or create missing ones |
| **Deploy** | Copy the vendor QCOW2, build the registration ISO and start the guest |
| **Verify** | Check bridge membership, IP ownership, routes and DHCP configuration |
| **Diagnose** | Show network state, DHCP leases and the guest serial console |
| **Remove** | Use ownership records to identify the VM, media and networks for cleanup |

## Architecture

The vSocket runs as a guest on Ubuntu. WAN1 uses NAT for Internet access. LAN1 connects to a dedicated host port through a Linux bridge. MGMT and WAN2 are optional.

```mermaid
flowchart LR
    subgraph host["Ubuntu KVM host"]
        subgraph guest["Cato vSocket"]
            W1["WAN1"]
            L1["LAN1"]
            M["MGMT"]
            W2["WAN2"]
        end
        W1 --- NAT["kvmwan1 · NAT"]
        L1 --- BR["kvmlan1 · Bridge"]
        M -.- ISO["kvmmgmt · Isolated"]
        ISO -.- ADMIN["Host management"]
        W2 -.- NAT2["Separate NAT network"]
    end
    NAT ---|ens3| NET["Internet"]
    NET --- CLOUD["Cato Cloud"]
    BR ---|ens4| LAN["Local network"]
    NAT2 -.- UP["Second uplink"]
    classDef cato fill:#00467F,stroke:#0078D4,color:#FFFFFF
    class W1,L1,M,W2,CLOUD cato
```

Solid lines show required connections. Dotted lines show optional ones. The names come from the [configuration template](config.example.yaml). Replace them with your host's interface names.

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

After [installing the dependencies](#install-dependencies), open the project directory on Ubuntu. Identify the WAN uplink, dedicated LAN port and SSH route.

```bash
ip -br link
ip -br address
ip -4 route show
```

Create a private configuration beside the installer. This preserves an existing `config.yaml`. For IBM Cloud, start with the [platform guide](docs/ibm-cloud.md).

```bash
chmod +x kvm-vsocket.py
test -e config.yaml || install -m 600 config.example.yaml config.yaml
```

Edit `config.yaml` with your [image path, site serial and network settings](#configuration). Keep the serial out of tracked files. Preview the plan without running any deployment commands.

```bash
./kvm-vsocket.py create --show-commands
```

> [!WARNING]
> Creating a missing LAN bridge can apply Netplan across the host. Arrange recovery console access first. If the LAN port carries SSH or custom routes, configure the bridge manually and verify connectivity before continuing.

Review the plan, then deploy. To inspect the networks and VM XML before first boot, use the [staged workflow](#network-management) first.

```bash
./kvm-vsocket.py create
```

Run `./kvm-vsocket.py status` and confirm the VM is running with autostart enabled. Check that the site shows **Connected** in CMA, then [verify connectivity](#deployment-verification).

## Configuration

The installer reads `config.yaml` beside [kvm-vsocket.py](kvm-vsocket.py). See [config.example.yaml](config.example.yaml) for all settings and comments. Review these fields before first boot.

| Field | What to enter |
| --- | --- |
| `image_source` | Absolute path to the unused vendor QCOW2 |
| `serial` | Quoted CMA site serial, including dashes, in place of `null` |
| `interfaces.wan1.host.uplink_nic` | Ubuntu interface with Internet access |
| `interfaces.lan1.host.bridge_port` | Dedicated LAN interface |
| `interfaces.lan1.bridge.expected_host_ipv4` | Ubuntu's LAN bridge address with prefix, such as `192.168.200.19/26` |
| `seed_network.LAN1` | For a static guest address, enable the [LAN1 example](#static-lan1) and match it to CMA |

Check the [network ranges](#network-interfaces) against your environment. Remove the optional `mgmt` block if you do not need a management interface.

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

## Network management

Use this sequence **before** `create` if you want to inspect the networks and domain XML first. Run one command at a time. Confirm recovery console access before applying Netplan.

| Command | Effect |
| --- | --- |
| `./kvm-vsocket.py network-create` | Makes real network changes. Reuses compatible networks and bridges or provisions missing ones. |
| `./kvm-vsocket.py check-network` | Checks links, bridge membership, addresses, applicable LAN routes and libvirt definitions. |
| `./kvm-vsocket.py create --dry-run` | Requires existing networks. Creates temporary media and a transient libvirt pool, then prints VM XML without starting the guest. |

Review the results, then run `./kvm-vsocket.py create` when ready.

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

## Deployment verification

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

## Deploying on IBM Cloud

The [IBM Cloud VPC guide](docs/ibm-cloud.md) covers nested virtualization support, separate WAN and LAN subnets, virtual network interface settings and cutover checks. Use the [IBM Cloud example](examples/ibm-cloud.yaml) for a new deployment and adapt the addresses to your VPC.

The [lab results](docs/ibm-cloud-lab.md) document successful bidirectional VPC connectivity. They also identify the forwarding and end-to-end tests that remain open.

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

## Tests

Run from the repository root with PyYAML installed. Tests use temporary files and mocked host commands. The XPath test also needs `xmllint` and skips when it is unavailable.

```bash
python3 -B -m unittest discover -s tests -v
```

## Security notes

- Run the installer as a regular user. Review the script and configuration before granting `sudo` access.
- Keep `config.yaml` private with mode `600`. In older checkouts, run `git ls-files -- config.yaml` before entering the serial. If it prints a filename, the file is still tracked.
- The seed ISO contains the CMA serial. Keep it, working disks, console logs and vendor images out of Git. See [.gitignore](.gitignore).
- Restrict access to the Socket WebUI. Review diagnostics for private addresses, MACs and other host details before sharing them.
- Report security issues privately to the maintainer.

## Repository layout

```text
kvm-vsocket.py             Installer and command-line interface
config.example.yaml        Generic configuration template
config.yaml                Private local configuration (Git ignores this file)
examples/ibm-cloud.yaml    IBM Cloud configuration example
docs/ibm-cloud.md          IBM Cloud VPC deployment guide
docs/ibm-cloud-lab.md      Reference topology and validation results
tests/test_installer.py    Local regression tests
```

## Author and license

Created and maintained by [Gustavo Albuquerque](https://github.com/andregca) at **Cato Networks**.

Licensed under the **Apache License, Version 2.0**. See [LICENSE](LICENSE).
