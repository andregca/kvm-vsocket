# IBM Cloud VPC lab results

This page records one deployment. For a new project, start with the [deployment guide](ibm-cloud.md). The addresses, interface names and test results below apply only to this lab.

This single-vSocket proof of concept uses nested KVM on Ubuntu in Dallas
(`us-south-1`, VPC `vpc-test`, VSI `ubuntu`). It has no HA. Keep the existing
IPsec path available while validating the migration. The installer makes
no IBM Cloud API changes.

## Address ownership

| Interface | IBM subnet | Ubuntu | vSocket |
| --- | --- | --- | --- |
| WAN1 | test01, 192.168.100.0/26 | ens3, 192.168.100.16/26, floating IP for Internet | kvm-wan1, NAT via kvmwan1 192.168.50.1/24, DHCP .50–.200 |
| LAN1 | test02, 192.168.200.0/26 | ens4 as a port only, kvmlan1 192.168.200.19/26 | kvm-lan1, static 192.168.200.20/26 |
| MGMT | Host only | kvmmgmt 192.168.60.1/24 | kvm-mgmt, isolated DHCP .50–.99 |

Use separate VPC subnets and separate host interfaces. Confirm that ens3
carries SSH and the default route. Have console access before applying Netplan.
Verify nested virtualization and access to /dev/kvm on the VSI.

IBM enabled **Allow IP spoofing** and registered **192.168.200.20 as a
secondary IP** on the LAN VNI with primary IP 192.168.200.19. Both changes
preceded the successful peer test. Their independent necessity remains
unknown. Review spoofing permissions with the cloud administrator. Protocol
state filtering was disabled and infrastructure NAT enabled in the lab.
The installer leaves these settings unchanged. IBM documents separate
[IP and MAC spoofing controls](https://cloud.ibm.com/docs/vpc?topic=vpc-ip-spoofing-about).
Allowing IP spoofing does not disable MAC filtering.

**Keep .20 exclusively on LAN1 inside the guest.** Registering the address
on the IBM VNI does not mean adding it to Ubuntu. The only Ubuntu address
on this subnet belongs to kvmlan1. The subnet gateway is 192.168.200.1.

## Connectivity results

After both LAN VNI changes, IBM and Alestra confirmed that a VPC peer could
reach vSocket LAN1. The vSocket also successfully initiated pings to VPC
peers and the subnet gateway.

| Test | Result |
| --- | --- |
| Ubuntu → 192.168.200.1 | Passed after removing the duplicate host address |
| VPC peer → Ubuntu and vSocket LAN1 | Passed, with ICMP redirects observed |
| vSocket → 192.168.200.1 and VPC peers | Passed |
| IBM Power → regular VPC VM | Passed |
| IBM Power ↔ vSocket | Pending |
| End-to-end application traffic through Cato Cloud and return routing | Pending |
| Reboot and DHCP renewal persistence | Pending |

## Lab verification commands

Run the following before and after a controlled Ubuntu reboot, and again
after DHCP renewal. Record the results locally.

```bash
./kvm-vsocket.py check-network
./kvm-vsocket.py network-show
ip -br address show dev ens4
ip -br address show dev kvmlan1
ip -4 route get 192.168.200.20
ip -4 route get 192.168.200.1
ping -I kvmlan1 -c 3 192.168.200.1
```

Expect no global address on ens4 and direct routes via kvmlan1 sourced
from .19. In the lab, an unscoped dhclient launched by cloud-init vendor-data
added .19 to ens4 despite Netplan DHCP being off. The connected route used
ens4. After the unintended lease was removed and .19 remained only on
kvmlan1, Ubuntu received 3/3 gateway replies at about 0.3 ms. Check the
reported PID's parent, service and interface scope before any intervention.
Preserve WAN DHCP, SSH and cloud-init. Reboot persistence remains open.

Before IBM's changes, ten guest ARP requests left ens4 without replies
while Ubuntu received replies. Afterward another VPC VM received 4/4
replies from .19 and 6/6 from .20, with ICMP host redirects from .19
pointing to .20. **Transparent bridging remains unconfirmed.**

- Identify the current LAN tap and MAC with
  `virsh --connect qemu:///system domiflist kvm-vsocket`. Compare the
  forwarding database and ARP entries with those on the peer.
- During authorized tests, run `sudo tcpdump -eni ens4 'arp or icmp'`
  and the same capture on the LAN tap in a second terminal. Compare
  Ethernet addresses, ARP replies, IP TTL and redirect sources for the
  same packets. Check whether peers resolve .20 to the guest or host MAC.
  A TTL decrement across Ubuntu would support a routed hop. Correlate
  with forwarding, proxy ARP, redirect settings and reverse-path filtering
  before drawing conclusions. Leave sysctls unchanged during diagnosis.
- Repeat the successful vSocket-initiated tests after any network changes.
  Use the gateway and available VPC peers (192.168.200.4 and 192.168.200.5
  in this lab). Confirm the LAN1 source address and capture both directions.
- IBM verified Power server 172.0.100.5 in 172.0.100.0/26 to a regular
  VPC VM through Transit Gateway and BGP. Verify advertised prefixes,
  selected next hops and return routes for the vSocket separately.
- Before cutover, prove bidirectional application traffic through Cato
  Cloud, correlate CMA events with captures, and verify return routing
  and recovery after reboot. Production readiness remains open.
