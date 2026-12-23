# Deploy a Cato KVM vSocket in IBM Cloud VPC

Use this guide to plan, deploy and verify a single vSocket on an Ubuntu KVM host in IBM Cloud VPC. It covers separate WAN and LAN interfaces and optional host-only management. High availability is outside its scope.

The installer manages Ubuntu networking, libvirt and the guest. Your cloud administrator manages IBM Cloud resources and routes. Your Cato administrator creates the site and configures the Cato Management Application (CMA).

## Prerequisites

> [!NOTE]
> The IBM Solutions Architect confirmed support for nested virtualization on the IBM Cloud Virtual Server Instance (VSI) used in the [proof of concept](ibm-cloud-lab.md). The project team successfully ran the KVM vSocket on that VSI in collaboration with IBM.
>
> [IBM’s public documentation](https://cloud.ibm.com/docs/vpc?topic=vpc-troubleshoot-enable-nested-virtualization) lists nested virtualization on VSIs as unsupported. Confirm availability and support for your specific deployment with your IBM Solutions Architect.

## 1. Plan the deployment

Record the region, zone, VPC, host, subnet IDs and virtual network interface (VNI) IDs for this deployment. Select the address ranges with the network team before editing the [example YAML](../examples/ibm-cloud.yaml). All values in the example are illustrative.

| Connection | Project input | Where it goes |
| --- | --- | --- |
| WAN uplink | Internet-facing VPC subnet and corresponding Ubuntu NIC | `interfaces.wan1.host.uplink_nic` |
| WAN1 guest network | Private libvirt NAT subnet, bridge gateway and DHCP pool | `interfaces.wan1.bridge.host_ipv4` and `interfaces.wan1.libvirt.dhcp_pool` |
| LAN uplink | Separate VPC subnet and dedicated Ubuntu NIC | `interfaces.lan1.host.bridge_port` |
| Ubuntu LAN address | LAN VNI primary IPv4 address with the subnet prefix | `interfaces.lan1.bridge.expected_host_ipv4` |
| vSocket LAN1 | Different available IP in the LAN subnet and its dotted netmask | `seed_network.LAN1.address` and `seed_network.LAN1.netmask` |
| Optional MGMT | Isolated host-only subnet, bridge gateway and DHCP pool | `interfaces.mgmt.bridge.host_ipv4` and `interfaces.mgmt.libvirt.dhcp_pool` |

Use distinct physical interfaces and VPC subnets for WAN and LAN. Keep the private libvirt NAT and MGMT ranges separate from each other, VPC subnets and routed destinations. The WAN1 guest receives an address on the libvirt NAT network. The Ubuntu uplink retains its IBM VPC address.

Identify a LAN peer, the subnet gateway, a remote application endpoint and the expected return route. Record the existing connectivity path and how to restore it before changing routes.

## 2. Prepare IBM Cloud networking

Provide Internet egress and DNS through the WAN interface. Review security groups, network ACLs and route tables for the traffic your deployment requires, including replies. Keep management access restricted to authorized systems.

### LAN VNI settings

Map each VNI to its Ubuntu interface using the VNI details and `ip -br link`. Check the mapping on every host before moving an address or changing a VNI.

| Setting | Decision for this deployment |
| --- | --- |
| Primary IPv4 | Keep the VNI primary address on the Ubuntu LAN bridge after provisioning. The physical bridge member must have no global IP. |
| [Secondary IPv4](https://cloud.ibm.com/docs/vpc?topic=vpc-attach-secondary-ip-addresses) | Review whether to register the guest LAN1 address on this VNI. If registered, assign it only inside the vSocket. Never add it as an Ubuntu address. |
| [Allow IP spoofing](https://cloud.ibm.com/docs/vpc?topic=vpc-ip-spoofing-about) | Review source address requirements with the cloud administrator. Scope any approved change to the intended VNI. IBM enforces MAC filtering separately. |
| Protocol state filtering and infrastructure NAT | Record existing values. Evaluate changes against the traffic design with IBM before modifying them. |

The reference deployment achieved bidirectional VPC connectivity after secondary IP registration and Allow IP spoofing were applied together. The tests did not isolate either setting. Confirm how the upstream network handles the guest MAC before relying on transparent bridging.

## 3. Check the Ubuntu host

Follow the [host prerequisites and package installation](../README.md#before-you-start). Confirm access to a recovery console. Check which interface carries SSH, including any management routes outside the default table.

```bash
sudo virt-host-validate qemu
ip -br link
ip -br address
ip -4 rule show
ip -4 route show table all
ip -6 route show table all
```

Confirm that KVM acceleration works and that the intended LAN port can be moved safely. Review existing Netplan definitions, independent DHCP clients and any VLAN, bond or routing dependencies. If the LAN port carries management traffic or needs custom routing, plan the bridge manually before provisioning. The installer can reuse an existing bridge.

## 4. Configure the site and installer

Create a **vSocket KVM** site in CMA following the [Cato KVM guide](https://knowledge.catonetworks.com/docs/configuring-a-kvm-vsocket-site). Set **Native Range** to the VPC LAN subnet CIDR and **Local IP** to the guest LAN1 address. Keep the site serial private.

From the installer directory on Ubuntu, prepare the local configuration. The copy command leaves an existing file in place.

```bash
chmod +x kvm-vsocket.py
test -e config.yaml || install -m 600 examples/ibm-cloud.yaml config.yaml
nano config.yaml
```

If a configuration already exists, compare it with the [IBM Cloud example](../examples/ibm-cloud.yaml). In a Git checkout, confirm that `git ls-files -- config.yaml` returns no output before entering the serial.

- Set `name`, the absolute path to an unused vendor QCOW2 in `image_source`, and the quoted CMA serial in `serial`.
- Apply the interface mapping and address plan from step 1. Remove the `mgmt` block if unused.
- For static LAN1, set `addressing_type: Static`, `address` and `netmask`. The LAN gateway and DNS are optional for this bootstrap.
- Preserve the [validated first-boot configuration](../README.md#vm-and-first-boot). Keep the original disk image untouched and the generated seed ISO private.

## 5. Deploy

Run each command separately. Review the plan and stop on errors before proceeding.

```bash
./kvm-vsocket.py create --show-commands
./kvm-vsocket.py network-create
./kvm-vsocket.py check-network
./kvm-vsocket.py create --dry-run
./kvm-vsocket.py create
./kvm-vsocket.py status
./kvm-vsocket.py network-show
```

This staged workflow lets you inspect the network before first boot. `network-create` can apply Netplan across the host. Verify SSH and the WAN route immediately afterward. The dry run creates temporary media and a transient pool to print VM XML. For subsequent deployments, `create` can provision missing networks itself.

## 6. Verify before cutover

Record actual results for each project. Use permitted test traffic if ICMP is restricted.

| Check | Acceptance criteria |
| --- | --- |
| Ubuntu networking | The LAN bridge owns the primary IP, the port has no global address and Ubuntu does not own the guest IP. SSH, DNS and WAN access still work. |
| Local routing | Run `ip -4 route get <destination>` for the guest IP and LAN gateway. Both use the LAN bridge and the intended Ubuntu source IP. |
| Guest bootstrap | The VM runs with autostart, CMA shows Connected and LAN1 has the planned address. If MGMT is enabled, match its generated MAC to the DHCP lease and open the WebUI from Ubuntu. |
| VPC reachability | A LAN peer reaches LAN1. The vSocket initiates traffic to the gateway and LAN peers. Confirm the source address and responses in each direction. |
| Remote networks, if used | Verify route advertisements, selected next hops and return paths for each remote prefix, including any Transit Gateway or BGP connections. |
| Cato Cloud | Test representative application traffic in both required directions. Correlate CMA events with endpoint observations to confirm the intended path. |
| Persistence | After a controlled reboot and DHCP renewal, repeat the host, guest and traffic checks. Verify autostart and address ownership. |

Keep the existing connectivity path available until the required checks pass. Successful pings establish IP reachability. They cannot distinguish transparent bridging from host routing.

## 7. Troubleshoot and recover

- **A bridge port regains an IP.** Run `check-network` and inspect the reported DHCP process, parent service and interface scope. Preserve WAN DHCP, SSH and cloud-init. Repeat checks after lease renewal.
- **Ubuntu reaches a peer but the guest cannot.** Compare ARP neighbors and the bridge forwarding database in `network-show`. Verify the LAN VNI mapping, guest address registration, security policy and MAC handling.
- **ICMP redirects appear.** Compare Ethernet addresses, TTL and ARP replies on the guest tap and physical LAN port. Review forwarding, proxy ARP, redirects and reverse-path filtering before changing settings.
- **WebUI works but CMA is disconnected.** Verify WAN DNS and Internet connectivity. For `no_cloudinit_data`, check the [seed and firmware settings](../README.md#vm-and-first-boot) and confirm the disk was unused at first boot.

If validation fails, pause cutover and restore the previous traffic path with the network team. Review [teardown](../README.md#teardown) before removing the VM. `destroy` discards the working guest disk. IBM Cloud VNI settings, routing changes and the CMA site require separate review and recovery.
