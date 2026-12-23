#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Create, inspect, or remove a Cato KVM vSocket."""

import argparse
from contextlib import contextmanager
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import uuid
from xml.etree.ElementTree import Element, SubElement, tostring

try:
    import yaml
except ImportError:
    sys.exit("PyYAML is required. On Ubuntu: sudo apt install python3-yaml")

URI = "qemu:///system"
VIRSH = ["virsh", "--connect", URI]
LOG_DIR = Path("/var/log/libvirt/qemu")
DEFAULT_LOG_NAME = "{vm_name}.log"
NET_DIR = Path("/sys/class/net")
NETPLAN_DIR = Path("/etc/netplan")
NETWORK_ACTIONS = ("network-create", "network-status", "network-show", "network-destroy")
PRIVILEGED_ACTIONS = {"create", "destroy", "network-create", "network-destroy"}
DEFAULT_STORAGE = "/var/lib/libvirt/images"
DEFAULT_FIRMWARE = {
    "loader": "/usr/share/OVMF/OVMF_CODE_4M.fd",
    "nvram_template": "/usr/share/OVMF/OVMF_VARS_4M.fd",
}
SCRIPT = Path(__file__).resolve()
DEFAULT_CONFIG = SCRIPT.with_name("config.yaml")
READ_ONLY_VIRSH = {"list", "dominfo", "domiflist", "domifaddr",
                  "net-info", "net-dumpxml", "net-list", "net-dhcp-leases"}
LIBVIRT_ACCESS_ERRORS = ("permission denied", "access denied", "authentication failed",
                         "authentication unavailable", "authorization not available")
ROLE_ORDER = ("wan1", "lan1", "mgmt", "wan2")
FORWARD_MODE = {"wan1": "nat", "lan1": "bridge", "mgmt": "isolated", "wan2": "nat"}
BR_STATE_FORWARDING = "3"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
SERIAL = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+")


class ConfigError(ValueError):
    pass


class ConfigLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        keys = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in keys:
                raise ConfigError(f"Expected unique string keys at line {key_node.start_mark.line + 1}")
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


def mapping(value, required, optional, label):
    if not isinstance(value, dict):
        raise ConfigError(f"{label} must be a mapping")
    missing = set(required) - value.keys()
    unknown = value.keys() - set(required) - set(optional)
    if missing or unknown:
        raise ConfigError(f"{label}: missing keys {sorted(missing)}, unknown keys {sorted(unknown)}")
    return value


def checked_name(value, label, limit=80):
    if not isinstance(value, str) or len(value) > limit or not NAME.fullmatch(value):
        raise ConfigError(f"{label} must be a name using letters, numbers, dots, underscores or dashes")
    return value


def absolute_path(value, label):
    if not isinstance(value, str) or "," in value or any(ord(char) < 32 for char in value):
        raise ConfigError(f"{label} must be an absolute path without commas or control characters")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise ConfigError(f"{label} must be an absolute path without '..' components")
    return path


def read_config(path):
    with path.open(encoding="utf-8") as stream:
        contents = stream.read(65537)
    if len(contents) > 65536:
        raise ConfigError("Configuration exceeds 64 KiB")
    try:
        parsed = yaml.load(contents, Loader=ConfigLoader)
    except yaml.YAMLError:
        raise ConfigError("Invalid YAML in configuration (contents withheld)") from None
    return mapping(
        parsed,
        ("name",), ("machine", "memory_mib", "vcpus", "disk_image", "seed_iso",
                    "interfaces", "console_log", "storage_dir", "image_source", "serial", "firmware", "seed_network"),
        "configuration",
    )


def log_path(config):
    value = config.get("console_log")
    if value is None:
        return None
    section = mapping(value, ("enable",), ("log_dir", "log_name"), "console_log")
    if not isinstance(section["enable"], bool):
        raise ConfigError("console_log.enable must be true or false")
    if not section["enable"]:
        return None
    log_dir = absolute_path(section.get("log_dir", str(LOG_DIR)), "console_log.log_dir")
    template = section.get("log_name", DEFAULT_LOG_NAME)
    if not isinstance(template, str):
        raise ConfigError("console_log.log_name must be a string")
    try:
        log_name = template.format(vm_name=checked_name(config["name"], "name"))
    except (KeyError, IndexError, ValueError) as error:
        raise ConfigError(f"console_log.log_name only supports the {{vm_name}} placeholder: {error}")
    if not NAME.fullmatch(log_name) or log_name.endswith("/"):
        raise ConfigError("console_log.log_name must be a file name using letters, numbers, dots, underscores or dashes")
    return log_dir / log_name


def log_stat(path):
    try:
        details = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(details.st_mode):
        raise ConfigError(f"Use a regular file for console_log: {path}")
    return details


def interface_fields(role, raw):
    label = f"interfaces.{role}"
    lan = role == "lan1"
    raw = mapping(raw, ("libvirt", "bridge") if role == "mgmt" else ("libvirt", "bridge", "host"),
                  (), label)
    libvirt = mapping(raw["libvirt"], ("name",) if lan else ("name", "dhcp_pool"),
                      (), f"{label}.libvirt")
    bridge = mapping(raw["bridge"], ("name",) if lan else ("name", "host_ipv4"),
                     ("expected_host_ipv4",) if lan else (), f"{label}.bridge")
    entry = {"libvirt_network": libvirt["name"], "linux_bridge": bridge["name"]}
    if lan:
        host = mapping(raw["host"], ("bridge_port",), (), f"{label}.host")
        entry["host_bridge_port"] = host["bridge_port"]
        if "expected_host_ipv4" in bridge:
            entry["expected_host_bridge_ipv4"] = bridge["expected_host_ipv4"]
    else:
        pool = mapping(libvirt["dhcp_pool"], ("start", "end"), (), f"{label}.libvirt.dhcp_pool")
        entry.update(host_bridge_ipv4=bridge["host_ipv4"], guest_dhcp_start=pool["start"],
                     guest_dhcp_end=pool["end"])
        if FORWARD_MODE[role] == "nat":
            host = mapping(raw["host"], ("uplink_nic",), (), f"{label}.host")
            entry["host_uplink_nic"] = host["uplink_nic"]
    return entry


def parse_interfaces(raw):
    mapping(raw, ROLE_ORDER[:2], ROLE_ORDER[2:], "interfaces")
    interfaces = []
    networks, bridges = set(), set()
    subnets = []
    for role in ROLE_ORDER:
        if role not in raw:
            continue
        entry = interface_fields(role, raw[role])
        network = checked_name(entry["libvirt_network"], f"{role}.libvirt.name")
        bridge = checked_name(entry["linux_bridge"], f"{role}.bridge.name", limit=15)
        if "host_bridge_port" in entry:
            checked_name(entry["host_bridge_port"], f"{role}.host.bridge_port", limit=15)
        if "host_uplink_nic" in entry:
            checked_name(entry["host_uplink_nic"], f"{role}.host.uplink_nic", limit=15)
        if network in networks:
            raise ConfigError(f"Libvirt network {network} is assigned more than once")
        if bridge in bridges:
            raise ConfigError(f"Linux bridge {bridge} is assigned more than once")
        networks.add(network)
        bridges.add(bridge)
        if role == "lan1":
            if "expected_host_bridge_ipv4" in entry:
                host = ipv4_with_prefix(entry["expected_host_bridge_ipv4"], f"{role}.bridge.expected_host_ipv4")
                if host.ip in (host.network.network_address, host.network.broadcast_address):
                    raise ConfigError("lan1: invalid host bridge address")
                subnet = host.network
            else:
                subnet = None
        else:
            subnet = validate_dhcp(entry, role)
        if subnet is not None:
            if any(subnet.overlaps(other) for other in subnets):
                raise ConfigError(f"{role}: host bridge subnet {subnet} overlaps another configured network")
            subnets.append(subnet)
        interfaces.append({"role": role, **entry})
    port = next(item["host_bridge_port"] for item in interfaces if item["role"] == "lan1")
    if any(item.get("host_uplink_nic") == port for item in interfaces):
        raise ConfigError(f"LAN bridge port {port} cannot also be a WAN uplink")
    return interfaces


def forward_mode(entry):
    return FORWARD_MODE[entry["role"]]


def ipv4_with_prefix(value, label):
    if not isinstance(value, str) or "/" not in value:
        raise ConfigError(f"{label} must be an IPv4 address with a prefix length")
    try:
        return ipaddress.IPv4Interface(value)
    except ValueError as error:
        raise ConfigError(f"{label} is not a valid IPv4 address and prefix") from error


def validate_dhcp(entry, role):
    interface = ipv4_with_prefix(entry["host_bridge_ipv4"], f"{role}.bridge.host_ipv4")
    subnet = interface.network
    if interface.ip in (subnet.network_address, subnet.broadcast_address):
        raise ConfigError(f"{role}: invalid host bridge IP {interface.ip} for {subnet}")
    first, last = (entry[key] for key in ("guest_dhcp_start", "guest_dhcp_end"))
    if not isinstance(first, str) or not isinstance(last, str):
        raise ConfigError(f"{role}: guest DHCP endpoints must be IPv4 address strings")
    try:
        first, last = ipaddress.IPv4Address(first), ipaddress.IPv4Address(last)
    except ValueError as error:
        raise ConfigError(f"{role}: guest DHCP endpoints must be valid IPv4 addresses") from error
    if not subnet.network_address < first <= last < subnet.broadcast_address or first <= interface.ip <= last:
        raise ConfigError(f"{role}: guest DHCP range must fit {subnet} and exclude host bridge IP {interface.ip}")
    return subnet


def network_xml(entry, network_uuid):
    root = Element("network")
    SubElement(root, "name").text = entry["libvirt_network"]
    SubElement(root, "uuid").text = network_uuid
    mode = forward_mode(entry)
    if mode != "isolated":
        forward = SubElement(root, "forward", mode=mode)
        if uplink := entry.get("host_uplink_nic"):
            forward.set("dev", uplink)
    SubElement(root, "bridge", name=entry["linux_bridge"])
    if address := entry.get("host_bridge_ipv4"):
        interface = ipaddress.IPv4Interface(address)
        ip = SubElement(root, "ip", address=str(interface.ip), prefix=str(interface.network.prefixlen))
        SubElement(SubElement(ip, "dhcp"), "range",
                   start=entry["guest_dhcp_start"], end=entry["guest_dhcp_end"])
    return tostring(root, encoding="unicode") + "\n"


def run(args, *, capture=False, timeout=180):
    kwargs = dict(check=True, timeout=timeout, text=True, capture_output=capture,
                  env={**os.environ, "LC_ALL": "C"})
    try:
        return subprocess.run(args, **kwargs)
    except subprocess.CalledProcessError as error:
        if (os.geteuid() == 0 or not capture or args[:3] != VIRSH
                or len(args) < 4 or args[3] not in READ_ONLY_VIRSH):
            raise
        stderr = (error.stderr or "").lower()
        if not any(message in stderr for message in LIBVIRT_ACCESS_ERRORS):
            raise
        print("Libvirt denied access. Retrying the read-only command with sudo.", file=sys.stderr)
        return subprocess.run(["sudo", "--", *args], **kwargs)


def elevated_command(options, action):
    args = ["sudo", "--", "/usr/bin/python3", str(SCRIPT),
            "--config", str(options.config.resolve()), "-console" if action == "console" else action]
    if options.force:
        args.append("--force")
    if options.dry_run:
        args.append("--dry-run")
    return args


def elevate(options, action):
    args = elevated_command(options, action)
    print(f"Requesting sudo for {action}.", file=sys.stderr, flush=True)
    os.execvp(args[0], args)


def virsh_info(command, name):
    output = run([*VIRSH, command, name], capture=True).stdout
    return dict((key.strip(), value.strip()) for key, _, value in
                (line.partition(":") for line in output.splitlines()) if key.strip())


def forwarding_command(entry):
    mode = forward_mode(entry)
    # Mode and uplink have been validated before interpolation into the selector.
    test = "not(forward)" if mode == "isolated" else f"forward/@mode='{mode}'"
    if uplink := entry.get("host_uplink_nic"):
        test += f" and (forward/@dev='{uplink}' or forward/interface/@dev='{uplink}')"
    if mode != "bridge":
        host = ipaddress.IPv4Interface(entry["host_bridge_ipv4"])
        first, last = entry["guest_dhcp_start"], entry["guest_dhcp_end"]
        ipv4 = "ip[not(@family) or @family='ipv4']"
        test += (f" and count({ipv4})=1 and {ipv4}[@address='{host.ip}'"
                 f" and (@prefix='{host.network.prefixlen}' or @netmask='{host.netmask}')"
                 f" and count(dhcp/range)=1 and dhcp/range[@start='{first}' and @end='{last}']]")
    return [*VIRSH, "net-dumpxml", "--xpath", f"/network[{test}]/name", entry["libvirt_network"]]


def bridge_netplan(entry, bridge):
    port = entry["host_bridge_port"]
    bridge_settings = {"interfaces": [port]}
    try:
        mac = (NET_DIR / port / "address").read_text(encoding="ascii").strip()
    except OSError:
        mac = ""
    if re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", mac):
        bridge_settings["macaddress"] = mac
    if address := entry.get("expected_host_bridge_ipv4"):
        bridge_settings["addresses"] = [address]

    return yaml.safe_dump({
        "network": {
            "version": 2,
            "ethernets": {port: {"dhcp4": False, "dhcp6": False, "accept-ra": False}},
            "bridges": {bridge: bridge_settings},
        },
    }, sort_keys=False)


def bridge_help(entry, bridge, issue):
    role, port = entry["role"], entry["host_bridge_port"]
    sample = bridge_netplan(entry, bridge).rstrip()
    check_link = shlex.join(["bridge", "link", "show", "dev", port])
    check_address = shlex.join(["ip", "-br", "addr", "show", "dev", bridge])
    return ConfigError(
        f"{role}: {issue}\n"
        f"Persistent Ubuntu setup: merge the following into the existing Netplan definition, "
        f"or add it with sudoedit /etc/netplan/99-cato-{role}.yaml.\n"
        f"Move any existing host addresses or routes on {port} to {bridge} that must stay on this segment.\n\n"
        f"{sample}\n\n"
        "Apply: sudo netplan generate && sudo netplan apply\n"
        f"Verify: {check_link}\n"
        f"        {check_address}\n"
        "Then rerun ./kvm-vsocket.py network-create.\n"
        "Netplan bridge examples: https://netplan.readthedocs.io/en/latest/examples/#how-to-configure-network-bridges"
    )


def validate_host_link(entry, bridge):
    if uplink := entry.get("host_uplink_nic"):
        flags = NET_DIR / uplink / "flags"
        if not flags.is_file() or not int(flags.read_text(encoding="ascii").strip(), 16) & 1:
            check = shlex.join(["ip", "-br", "link", "show", "dev", uplink])
            raise ConfigError(f"{entry['role']}: NAT uplink {uplink} is missing or administratively down.\n"
                              f"Host setup: configure and enable the intended uplink, or update host.uplink_nic.\n"
                              f"Verify: {check}; ip -4 route show")
    port = entry.get("host_bridge_port")
    if not port:
        return
    if not bridge:
        raise ConfigError(f"{entry['role']}: set bridge.name to the existing Linux bridge for host NIC {port}")
    if not (NET_DIR / bridge / "bridge").is_dir():
        raise bridge_help(entry, bridge, f"Linux bridge {bridge} is missing")
    member = NET_DIR / bridge / "brif" / port / "state"
    if not member.is_file():
        raise bridge_help(entry, bridge, f"{port} is not a member of {bridge}")
    try:
        carrier = (NET_DIR / port / "carrier").read_text(encoding="ascii").strip()
    except OSError:
        carrier = ""
    if carrier != "1":
        raise bridge_help(entry, bridge, f"{port} has no active carrier; check the host NIC and its upstream link")
    if member.read_text(encoding="ascii").strip() != BR_STATE_FORWARDING:
        raise bridge_help(entry, bridge, f"{port} is not in the forwarding state on {bridge}; check bridge/STP state")
    if global_addresses(port):
        raise ConfigError(f"{port} still has a global address. Check ip address show dev {port} and "
                          f"independent DHCP clients. Keep host addresses on {bridge} and verify WAN "
                          "and SSH access before changing networking.")
    if address := entry.get("expected_host_bridge_ipv4"):
        if ipaddress.IPv4Interface(address) not in global_addresses(bridge):
            raise bridge_help(entry, bridge, f"the expected host bridge IP {address} is missing")


def validate_forwarding(entry):
    role, network = entry["role"], entry["libvirt_network"]
    command = forwarding_command(entry)
    mode = forward_mode(entry)
    uplink = entry.get("host_uplink_nic")
    expected = f"{mode} via {uplink}" if uplink else mode
    if mode != "bridge":
        expected += (f" with {entry['host_bridge_ipv4']} and DHCP "
                     f"{entry['guest_dhcp_start']}–{entry['guest_dhcp_end']}")
    if run(command, capture=True).stdout.strip() != f"<name>{network}</name>":
        inspect = shlex.join([*VIRSH, "net-dumpxml", network])
        raise ConfigError(f"{role}: {network} is not configured for {expected}. Inspect it with {inspect}.")
    if port := entry.get("host_bridge_port"):
        return f"direct bridge via {port} (carrier up, forwarding)"
    return expected


def warn_dhcp_clients(port, proc=Path("/proc")):
    # Never display process arguments. An unscoped client may acquire a lease later.
    devices = {path.name for path in NET_DIR.iterdir()}
    for task in proc.glob("[0-9]*"):
        try:
            client = (task / "comm").read_text(errors="replace").strip()
            if client not in {"dhclient", "dhcpcd", "udhcpc"}:
                continue
            args = (task / "cmdline").read_bytes().decode(errors="replace").split("\0")[1:]
        except OSError:
            continue
        targets = devices.intersection(args)
        if not targets or port in targets or f"-i{port}" in args:
            print(f"Warning: {client} PID {task.name} may configure {port}. "
                  "Verify DHCP scope and ownership before proceeding.", file=sys.stderr)


def check_lan(config, interfaces, *, preflight=False):
    lan = next(item for item in interfaces if item["role"] == "lan1")
    bridge, port = lan["linux_bridge"], lan["host_bridge_port"]
    guest = next((item["address"] for item in seed_network_settings(config)
                  if item["name"] == "LAN1" and item["addressing_type"] == "Static"), None)
    if preflight:
        warn_dhcp_clients(port)
    if guest:
        links = json.loads(run(["ip", "-j", "-4", "address", "show"], capture=True).stdout)
        for link in links:
            if any(addr.get("local") == guest for addr in link.get("addr_info", [])):
                raise ConfigError(f"Guest LAN1 IP {guest} already belongs to host device {link['ifname']}")
    if preflight:
        return
    host = lan.get("expected_host_bridge_ipv4")
    if host:
        subnet = ipaddress.IPv4Interface(host).network
        routes = json.loads(run(["ip", "-j", "-4", "route", "show", "table", "main"], capture=True).stdout)
        connected = False
        for route in routes:
            dst = route.get("dst", "default")
            if dst == "default" or not ipaddress.IPv4Network(dst).subnet_of(subnet):
                continue
            if route.get("dev") != bridge or route.get("gateway") or route.get("type", "unicast") != "unicast":
                raise ConfigError(f"Conflicting LAN route for {dst}. Inspect ip -4 route show table main")
            if dst == str(subnet):
                connected = True
        if not connected:
            raise ConfigError(f"Missing direct LAN route for {subnet} on {bridge}")
        if guest:
            result = json.loads(run(["ip", "-j", "-4", "route", "get", guest], capture=True).stdout)
            source = str(ipaddress.IPv4Interface(host).ip)
            if (not result or result[0].get("dev") != bridge or result[0].get("gateway")
                    or result[0].get("prefsrc", source) != source):
                raise ConfigError(f"Expected a direct route to {guest} via {bridge} from {source}. Inspect ip -4 rule show")


def validate_networks(interfaces, config, *, prechecked=False):
    if not prechecked:
        warn_dhcp_clients(interfaces[1]["host_bridge_port"])
    for entry in interfaces:
        validate_host_link(entry, entry["linux_bridge"])
    check_lan(config, interfaces)
    bridges = set()
    defined = set(network_list("--all", "--name"))
    for entry in interfaces:
        role, network = entry["role"], entry["libvirt_network"]
        if network not in defined:
            raise ConfigError(f"{role}: libvirt network {network} is missing. Run network-create.")
        info = virsh_info("net-info", network)
        if info.get("Active") != "yes":
            start = shlex.join([*VIRSH, "net-start", network])
            raise ConfigError(f"{role}: libvirt network {network} is inactive. Start it with {start}.")
        bridge = info.get("Bridge")
        expected = entry["linux_bridge"]
        if not bridge:
            raise ConfigError(f"{role}: libvirt network {network} does not report a Linux bridge")
        if bridge != expected:
            raise ConfigError(f"{role}: {network} uses bridge {bridge!r}, expected {expected}")
        checked_name(bridge, f"{role} bridge", limit=15)
        attachment = validate_forwarding(entry)
        if not (NET_DIR / bridge / "bridge").is_dir():
            raise ConfigError(f"{role}: libvirt bridge {bridge} is missing. Check the {network} definition "
                              "and libvirt's network service.")
        if bridge in bridges:
            raise ConfigError(f"Bridge {bridge} is shared by multiple vSocket interfaces")
        bridges.add(bridge)
        if info.get("Autostart") != "yes":
            cmd = shlex.join([*VIRSH, "net-autostart", network])
            print(f"Warning: {network} may be unavailable after host reboot. Enable it with {cmd}",
                  file=sys.stderr)
        print(f"OK {role}: {network} on {bridge} ({attachment})", file=sys.stderr)


def seed_ipv4(value, label):
    try:
        if not isinstance(value, str):
            raise ValueError
        return ipaddress.IPv4Address(value)
    except ValueError as error:
        raise ConfigError(f"{label} must be an IPv4 address") from error


def seed_network_settings(config):
    configured = config.get("seed_network", {})
    names = tuple(role.upper() for role in ROLE_ORDER)
    mapping(configured, (), names, "seed_network")
    if not configured:
        return []
    attached = {entry["role"].upper(): entry for entry in parse_interfaces(config.get("interfaces"))}
    address_keys = ("address", "netmask")
    uplink_keys = ("default_gw", "primary_dns")
    static_keys = (*address_keys, *uplink_keys, "secondary_dns")
    settings = []
    for name in names:
        if name not in configured:
            continue
        label = f"seed_network.{name}"
        if name not in attached:
            raise ConfigError(f"{label} requires a matching configured VM interface")
        item = mapping(configured[name], ("addressing_type",), static_keys, label)
        mode = item["addressing_type"]
        if mode == "DHCP":
            mapping(item, ("addressing_type",), (), label)
        elif mode == "Static":
            if name == "LAN1":
                mapping(item, ("addressing_type", *address_keys), (*uplink_keys, "secondary_dns"), label)
            else:
                mapping(item, ("addressing_type", *address_keys, *uplink_keys), ("secondary_dns",), label)
            validate_seed_static(item, attached[name], label)
            if name == "LAN1":
                lan = ipaddress.IPv4Network(f"{item['address']}/{item['netmask']}", strict=False)
                for role, entry in attached.items():
                    if role != name and lan.overlaps(ipaddress.IPv4Interface(entry["host_bridge_ipv4"]).network):
                        raise ConfigError(f"Static LAN1 subnet overlaps {role}")
        else:
            raise ConfigError(f"{label}.addressing_type must be Static or DHCP")
        settings.append({"name": name, **item})
    return settings


def validate_seed_static(item, attachment, label):
    address = seed_ipv4(item["address"], f"{label}.address")
    netmask = seed_ipv4(item["netmask"], f"{label}.netmask")
    for key in ("primary_dns", "secondary_dns"):
        if key in item:
            seed_ipv4(item[key], f"{label}.{key}")
    try:
        subnet = ipaddress.IPv4Network(f"{address}/{netmask}", strict=False)
    except ValueError as error:
        raise ConfigError(f"{label}.netmask must be a dotted IPv4 subnet mask") from error
    if subnet.netmask != netmask:
        raise ConfigError(f"{label}.netmask must be a subnet mask, not a wildcard mask")
    if address in (subnet.network_address, subnet.broadcast_address):
        raise ConfigError(f"{label}.address must be a usable address in {subnet}")
    if "default_gw" in item:
        gateway = seed_ipv4(item["default_gw"], f"{label}.default_gw")
        if gateway not in subnet or gateway in (subnet.network_address, subnet.broadcast_address, address):
            raise ConfigError(f"{label}.default_gw must be a different usable address in {subnet}")
    host_address = attachment.get("host_bridge_ipv4") or attachment.get("expected_host_bridge_ipv4")
    if host_address:
        host_interface = ipaddress.IPv4Interface(host_address)
        if address == host_interface.ip:
            raise ConfigError(f"{label}.address duplicates the Ubuntu bridge IP {host_interface.ip}")
        if subnet != host_interface.network:
            raise ConfigError(f"{label} must use the bridge subnet {host_interface.network}")
    if "guest_dhcp_start" in attachment:
        first, last = (ipaddress.IPv4Address(attachment[key])
                       for key in ("guest_dhcp_start", "guest_dhcp_end"))
        if first <= address <= last:
            raise ConfigError(f"{label}.address is inside the libvirt DHCP pool; use an address outside it")


def render_user_data(config):
    serial = config.get("serial")
    if not isinstance(serial, str) or len(serial) > 80 or not SERIAL.fullmatch(serial):
        raise ConfigError("Set serial to the Cato site serial number, including its dashes")
    lines = [f"serial = {json.dumps(serial)}"]
    for settings in seed_network_settings(config):
        lines.extend(("", "[[network]]"))
        for key in ("name", "addressing_type", "address", "netmask", "default_gw", "primary_dns", "secondary_dns"):
            if key in settings:
                lines.append(f"{key} = {json.dumps(settings[key])}")
    return "\n".join(lines) + "\n"


def media_config(config):
    source = absolute_path(config.get("image_source"), "image_source")
    return source, render_user_data(config)


def image_info_command(source):
    return ["qemu-img", "info", "-f", "qcow2", "--output=json", str(source)]


def validate_source_image(source):
    info = json.loads(run(image_info_command(source), capture=True).stdout)
    qcow2 = info.get("format-specific", {}).get("data", {})
    if info.get("backing-filename") or qcow2.get("data-file"):
        raise ConfigError("image_source must be a standalone QCOW2. Use the downloaded Cato image.")


def firmware_paths(config):
    paths = mapping(config.get("firmware", DEFAULT_FIRMWARE),
                    ("loader", "nvram_template"), (), "firmware")
    return (absolute_path(paths["loader"], "firmware.loader"),
            absolute_path(paths["nvram_template"], "firmware.nvram_template"))


def validate_install(config, name, log, source, *, check_networks=True):
    for firmware_file in firmware_paths(config):
        if not firmware_file.is_file() or not os.access(firmware_file, os.R_OK):
            raise ConfigError(f"Cannot read OVMF firmware file {firmware_file}. "
                              "Install the Ubuntu ovmf package or set the firmware paths in the YAML.")
    details = source.stat()
    if not stat.S_ISREG(details.st_mode) or not details.st_size:
        raise ConfigError(f"image_source must be an existing, nonempty regular file: {source}")
    if log:
        if not log.parent.is_dir():
            raise ConfigError(f"Console log directory is missing: {log.parent}")
        if log_stat(log) is not None:
            raise ConfigError(f"Preserving existing console log {log}. Archive it or choose a new log_name.")

    interfaces = parse_interfaces(config.get("interfaces"))
    if name in guest_list("--all", "--name"):
        raise ConfigError(f"VM {name} already exists. Inspect it with {shlex.join([*VIRSH, 'dominfo', name])}")
    if check_networks:
        validate_networks(interfaces, config)
    validate_source_image(source)


def install_command(config, name, log, disk, seed, *, domain_uuid=None):
    machine = checked_name(config.get("machine", "pc-q35-8.0"), "machine")
    memory, cpus = config.get("memory_mib", 4096), config.get("vcpus", 2)
    for key, value in (("memory_mib", memory), ("vcpus", cpus)):
        if type(value) is not int or value <= 0:
            raise ConfigError(f"{key} must be a positive integer")
    interfaces = parse_interfaces(config.get("interfaces"))
    serial = "pty"
    if log:
        serial += f",log.file={log},log.append=on"
    loader, template = firmware_paths(config)
    # Explicit pflash paths reproduce Cato's Option B rather than selecting host firmware.
    boot = f"hd,loader={loader},loader.readonly=yes,loader.type=pflash,nvram.template={template}"
    args = [
        "virt-install", "--connect", URI, "--name", name, "--virt-type", "kvm",
        "--machine", machine, "--memory", str(memory), "--vcpus", str(cpus),
        "--cpu", "host-passthrough", "--boot", boot,
        "--disk", f"path={disk},format=qcow2,bus=virtio",
        "--disk", f"path={seed},device=cdrom,format=raw,bus=sata,target.dev=sdc,readonly=on",
        "--graphics", "none", "--serial", serial, "--os-variant", "generic",
        "--controller", "usb,model=none", "--controller", "num_pcie_root_ports=0",
        "--import", "--noautoconsole", "--autostart",
    ]
    if domain_uuid:
        args.extend(("--uuid", domain_uuid))
    for entry in interfaces:
        args.extend(("--network", f"network={entry['libvirt_network']},model=virtio"))
    return args


def listed_values(output):
    return [value for line in output.splitlines() if (value := line.strip())]


def guest_list(*options):
    return listed_values(run([*VIRSH, "list", *options], capture=True).stdout)


@contextmanager
def storage_lock(storage):
    fd = os.open(storage, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ConfigError(f"Another installer operation is using {storage}") from error
        yield
    finally:
        os.close(fd)


def deployment_dir(storage, name, domain_uuid):
    return storage / f"{name}-{domain_uuid}"


def copy_image_command(source, disk):
    return ["cp", "--", str(source), str(disk)]


def seed_command(seed, user_data):
    graft_source = str(user_data).replace("\\", "\\\\").replace("=", "\\=")
    return ["genisoimage", "-quiet", "-V", "cidata", "-J", "-R",
            "-o", str(seed), "-graft-points", f"user-data={graft_source}"]


def generate_seed(seed, contents):
    with TemporaryDirectory(prefix="cato-user-data-") as temporary:
        user_data = Path(temporary) / "user-data"
        user_data.write_text(contents, encoding="ascii")
        user_data.chmod(0o600)
        run(seed_command(seed, user_data))
        seed.chmod(0o600)


def pool_name(domain_uuid):
    return f"cato-kvm-{domain_uuid}"


def pool_create_command(domain_uuid, directory):
    return [*VIRSH, "pool-create-as", pool_name(domain_uuid), "dir", "--target", str(directory)]


def pool_destroy_command(domain_uuid):
    return [*VIRSH, "pool-destroy", pool_name(domain_uuid)]


@contextmanager
def staging_pool(domain_uuid, directory):
    # A transient pool prevents virt-install from defining a persistent pool for this path.
    run(pool_create_command(domain_uuid, directory))
    try:
        yield
    finally:
        run(pool_destroy_command(domain_uuid))


def stop_command(domain_uuid, force):
    if force:
        return [*VIRSH, "destroy", domain_uuid, "--graceful"]
    return [*VIRSH, "shutdown", domain_uuid, "--mode", "acpi"]


def undefine_command(domain_uuid):
    return [*VIRSH, "undefine", domain_uuid, "--nvram", "--tpm", "--managed-save"]


def create_socket(config, name, log, storage, state):
    if os.path.lexists(state):
        raise ConfigError(f"Installer state already exists at {state}. Use destroy to clean up.")
    source, user_data = media_config(config)
    domain_uuid = str(uuid.uuid4())
    directory = deployment_dir(storage, name, domain_uuid)
    disk, seed = directory / "vsocket.qcow2", directory / "seed.iso"
    args = install_command(config, name, log, disk, seed, domain_uuid=domain_uuid)
    validate_install(config, name, log, source, check_networks=False)
    ensure_networks(config, name, storage)
    if os.path.lexists(directory):
        raise ConfigError(f"Deployment path already exists: {directory}")

    write_private(state, f"{domain_uuid}\n")

    try:
        directory.mkdir(mode=0o700)
        run(copy_image_command(source, disk), timeout=1800)
        disk.chmod(0o600)
        generate_seed(seed, user_data)
        directory.chmod(0o711)
        if log is not None and os.path.lexists(log):
            raise ConfigError(f"Preserving existing console log {log}")
        with staging_pool(domain_uuid, directory):
            run(args, timeout=600)
        info = virsh_info("dominfo", domain_uuid)
        if info.get("Autostart") != "enable":
            cmd = shlex.join([*VIRSH, "autostart", domain_uuid])
            raise ConfigError(f"VM was created, but autostart was not verified. To enable it, run: {cmd}")
    except (Exception, KeyboardInterrupt):
        print(f"Saved installer state at {state}. Use destroy to clear a partial deployment.", file=sys.stderr)
        raise
    print(f"{name}: state={info.get('State', 'unknown')}, autostart enabled.")
    print(f"Working disk: {disk}\nSeed ISO: {seed}")


def write_private(path, contents):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(contents)
        stream.flush()
        os.fsync(stream.fileno())


def read_private(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        details = os.fstat(stream.fileno())
        if not stat.S_ISREG(details.st_mode) or details.st_uid != os.geteuid() or details.st_mode & 0o077:
            raise ConfigError(f"Expected private installer state owned by the invoking user: {path}")
        contents = stream.read(limit + 1)
        if len(contents) > limit:
            raise ConfigError(f"Installer state is too large: {path}")
        return contents


def read_state(state):
    recorded = read_private(state, 64).strip()
    try:
        domain_uuid = str(uuid.UUID(recorded))
        if domain_uuid != recorded:
            raise ValueError
    except ValueError as error:
        raise ConfigError(f"Invalid installer UUID in {state}") from error

    return domain_uuid


def destroy_socket(name, storage, state, force):
    if not os.path.lexists(state):
        if name in guest_list("--all", "--name"):
            raise ConfigError(f"{name} exists without installer state at {state}; ownership cannot be verified")
        print(f"No installer deployment recorded for {name}.")
        return
    domain_uuid = read_state(state)
    if domain_uuid in guest_list("--all", "--uuid"):
        actual_name = run([*VIRSH, "domname", domain_uuid], capture=True).stdout.strip()
        if actual_name != name:
            raise ConfigError(f"Recorded UUID belongs to {actual_name!r}, expected {name!r}")
        if domain_uuid in guest_list("--uuid"):
            run(stop_command(domain_uuid, force))
            if not force:
                deadline = time.monotonic() + 20
                while domain_uuid in guest_list("--uuid") and time.monotonic() < deadline:
                    time.sleep(1)
            if domain_uuid in guest_list("--uuid"):
                raise ConfigError("VM is still active. Retry with destroy --force to power it off.")
        if domain_uuid in guest_list("--all", "--uuid"):
            run(undefine_command(domain_uuid))
    elif name in guest_list("--all", "--name"):
        raise ConfigError(f"A different VM now uses {name}; installer state has been preserved")

    if domain_uuid in guest_list("--all", "--uuid"):
        raise ConfigError("VM is still defined; retaining its working disk")
    directory = deployment_dir(storage, name, domain_uuid)
    pools = listed_values(run([*VIRSH, "pool-list", "--name"], capture=True).stdout)
    if pool_name(domain_uuid) in pools:
        run(pool_destroy_command(domain_uuid))
    if directory.is_symlink():
        raise ConfigError(f"Unexpected symlink at deployment directory: {directory}")
    if directory.exists():
        (directory / "vsocket.qcow2").unlink(missing_ok=True)
        (directory / "seed.iso").unlink(missing_ok=True)
        directory.rmdir()
    # Clean up deployments that used the earlier flat overlay layout.
    directory.with_name(directory.name + ".qcow2").unlink(missing_ok=True)
    state.unlink()
    print(f"Removed installer deployment for {name}.")


def network_list(*options):
    return listed_values(run([*VIRSH, "net-list", *options], capture=True).stdout)


def network_record(storage, name, network):
    return storage / f".{name}.cato-network.{network}"


def global_addresses(device):
    command = ["ip", "-j", "address", "show", "dev", device]
    return {
        ipaddress.ip_interface(f"{address['local']}/{address['prefixlen']}")
        for link in json.loads(run(command, capture=True).stdout)
        for address in link.get("addr_info", [])
        if address.get("scope") == "global" and address.get("family") in ("inet", "inet6")
    }


def network_references(network=None, bridge=None):
    tests = []
    if network:
        tests.append(f"source/@network='{network}'")
    if bridge:
        tests.append(f"source/@bridge='{bridge}'")
    expression = f"/domain/devices/interface[{' or '.join(tests)}]"
    for guest in guest_list("--all", "--uuid"):
        info = virsh_info("dominfo", guest)
        variants = [()]
        if info.get("Persistent") == "yes":
            variants.append(("--inactive",))
        for flags in variants:
            command = [*VIRSH, "dumpxml", *flags, "--xpath", expression, guest]
            if run(command, capture=True).stdout.strip():
                raise ConfigError(f"Network or bridge is referenced by VM {info.get('Name', guest)}")


def host_bridge_files(storage, name):
    return (NETPLAN_DIR / f"99-cato-managed-{name}.yaml",
            storage / f".{name}.cato-host-bridge.json")


def default_route_interfaces():
    devices = set()
    for family in ("-4", "-6"):
        query = ["ip", "-j", family, "route", "show", "table", "all", "default"]
        for route in json.loads(run(query, capture=True).stdout):
            devices.add(route.get("dev"))
            devices.update(hop.get("dev") for hop in route.get("nexthops", []))
    return devices


def apply_netplan():
    run(["netplan", "generate"])
    run(["netplan", "apply"])


def provision_host_bridge(entry, storage, name):
    bridge, port = entry["linux_bridge"], entry["host_bridge_port"]
    path, record = host_bridge_files(storage, name)
    if os.path.lexists(path) or os.path.lexists(record):
        raise ConfigError(f"Existing Netplan file or rollback record for {bridge}. "
                          "Inspect it or finish network-destroy before creating the bridge.")
    if not (NET_DIR / port).is_dir() or (NET_DIR / port / "master").exists():
        raise bridge_help(entry, bridge, f"{port} is missing or already attached to another device")
    if port in default_route_interfaces():
        raise ConfigError(f"{port} carries a host default route. Configure its bridge manually "
                          "so you can preserve host connectivity.")
    configured = yaml.safe_load(run(["netplan", "get", "bridges"], capture=True).stdout)
    if configured is not None and not isinstance(configured, dict):
        raise ConfigError("Could not identify the bridges in the existing Netplan configuration")
    if configured and bridge in configured:
        raise ConfigError(f"Netplan already defines {bridge}. Apply the existing configuration with "
                          "sudo netplan generate && sudo netplan apply, then rerun network-create.")
    before = global_addresses(port)
    address = entry.get("expected_host_bridge_ipv4")
    expected = {ipaddress.IPv4Interface(address)} if address else set()
    if before - expected:
        raise bridge_help(entry, bridge, f"{port} has host addresses that the installer cannot move "
                          "from the current YAML; preserve them in a manual bridge setup")
    data = {"bridge": bridge, "port": port, "original_had_ipv4": any(ip.version == 4 for ip in before),
            "original_addresses": sorted(map(str, before)),
            "yaml": bridge_netplan(entry, bridge)}
    write_private(record, json.dumps(data) + "\n")
    write_private(path, data["yaml"])
    print(f"Applying Netplan for {bridge} with port {port}.", flush=True)
    apply_netplan()
    for attempt in range(35):
        try:
            validate_host_link(entry, bridge)
        except ConfigError:
            if attempt == 34:
                raise
            time.sleep(1)
        else:
            return


def restore_host_bridge(storage, name):
    path, record = host_bridge_files(storage, name)
    if not os.path.lexists(record):
        return
    data = mapping(json.loads(read_private(record, 65536)),
                   ("bridge", "port", "original_had_ipv4", "yaml"), ("original_addresses",), "host bridge rollback record")
    bridge = checked_name(data["bridge"], "recorded Linux bridge", limit=15)
    port = checked_name(data["port"], "recorded bridge port", limit=15)
    if not isinstance(data["yaml"], str) or type(data["original_had_ipv4"]) is not bool:
        raise ConfigError(f"Invalid host bridge rollback record {record}")
    original = data.get("original_addresses")
    if original is not None and not isinstance(original, list):
        raise ConfigError(f"Invalid address snapshot in {record}")
    expected = {ipv4_with_prefix(value, "original address") for value in original or []}
    had_file = os.path.lexists(path)
    if had_file and (path.is_symlink() or read_private(path, 65536) != data["yaml"]):
        raise ConfigError(f"{path} was changed; preserving it and the rollback record")
    if (NET_DIR / bridge).exists() and not (NET_DIR / bridge / "bridge").is_dir():
        raise ConfigError(f"{bridge} now names a different Linux device; preserving it")
    if (NET_DIR / bridge / "bridge").is_dir():
        network_references(bridge=bridge)
        for network in network_list("--all", "--name"):
            if virsh_info("net-info", network).get("Bridge") == bridge:
                raise ConfigError(f"Bridge {bridge} is still referenced by libvirt network {network}")
        if bridge in default_route_interfaces():
            raise ConfigError(f"Bridge {bridge} now carries a default route; preserving it")
        ports = NET_DIR / bridge / "brif"
        if ports.is_dir() and any(member.name != port for member in ports.iterdir()):
            raise ConfigError(f"Bridge {bridge} has additional host ports; preserving it")
    path.unlink(missing_ok=True)
    try:
        run(["netplan", "generate"])
        # Netplan may leave virtual interfaces behind when their YAML is removed.
        if (NET_DIR / bridge / "bridge").is_dir():
            run(["ip", "link", "delete", "dev", bridge, "type", "bridge"])
        run(["netplan", "apply"])
    except (OSError, subprocess.SubprocessError, KeyboardInterrupt):
        if had_file and not os.path.lexists(path):
            write_private(path, data["yaml"])
            apply_netplan()
        raise
    if (NET_DIR / bridge).exists() or (NET_DIR / port / "master").exists():
        raise ConfigError(f"Unable to verify rollback of {bridge}; kept the record at {record}")
    if original is not None or data["original_had_ipv4"]:
        for attempt in range(25):
            actual = {ip for ip in global_addresses(port) if ip.version == 4}
            restored = actual == expected if original is not None else bool(actual)
            if restored:
                break
            if attempt != 24:
                time.sleep(1)
        else:
            raise ConfigError(f"Previous Netplan configuration was reapplied, but {port} does not "
                              f"match its original IPv4 configuration. Check its original DHCP/static configuration; "
                              f"the rollback record remains at {record}.")
    record.unlink()
    print(f"Reapplied Netplan for {port}. Verify routes and connectivity before continuing.")


def owned_network_records(storage, name):
    prefix = network_record(storage, name, "").name
    return sorted(path for path in storage.iterdir() if path.name.startswith(prefix))


def provision_networks(config, name, storage):
    interfaces = parse_interfaces(config.get("interfaces"))
    check_lan(config, interfaces, preflight=True)
    defined_networks = set(network_list("--all", "--name"))
    missing_host_bridge = None
    for entry in interfaces:
        network = entry["libvirt_network"]
        if network in defined_networks:
            info = virsh_info("net-info", network)
            bridge = info.get("Bridge")
            expected = entry["linux_bridge"]
            if bridge != expected:
                raise ConfigError(f"{entry['role']}: {network} uses bridge {bridge!r}, expected {expected}")
            validate_host_link(entry, bridge)
            validate_forwarding(entry)
            if info.get("Active") != "yes" and not network_record(storage, name, network).is_file():
                start = shlex.join([*VIRSH, "net-start", network])
                raise ConfigError(f"{network} already exists and is inactive. Start it with {start}.")
        else:
            bridge, mode = entry["linux_bridge"], forward_mode(entry)
            if mode == "bridge" and not os.path.lexists(NET_DIR / bridge):
                missing_host_bridge = entry
            else:
                validate_host_link(entry, bridge)
                if mode != "bridge" and (NET_DIR / bridge).exists():
                    raise ConfigError(f"Libvirt cannot create {network}: {bridge} already exists. "
                                      "Use a free bridge name for this managed network.")
    if missing_host_bridge:
        bridge = missing_host_bridge["linux_bridge"]
        for network in defined_networks:
            if virsh_info("net-info", network).get("Bridge") == bridge:
                raise ConfigError(f"An existing libvirt network already references {bridge}: {network}")
        provision_host_bridge(missing_host_bridge, storage, name)
    for entry in interfaces:
        network = entry["libvirt_network"]
        record = network_record(storage, name, network)
        defined = network in defined_networks
        if defined and not record.exists():
            print(f"Reusing preexisting libvirt network {network}", file=sys.stderr)
            continue
        if not defined:
            network_uuid = read_state(record) if record.exists() else str(uuid.uuid4())
            if not record.exists():
                write_private(record, f"{network_uuid}\n")
            with TemporaryDirectory(prefix="cato-network-") as temporary:
                definition = Path(temporary) / f"{network}.xml"
                definition.write_text(network_xml(entry, network_uuid), encoding="utf-8")
                run([*VIRSH, "net-define", "--validate", str(definition)])
        else:
            network_uuid = read_state(record)
        info = virsh_info("net-info", network)
        if info.get("UUID") != network_uuid:
            raise ConfigError(f"{network} differs from the installer record; preserving the network")
        if info.get("Active") != "yes":
            run([*VIRSH, "net-start", network_uuid])
        if info.get("Autostart") != "yes":
            run([*VIRSH, "net-autostart", network_uuid])
    validate_networks(interfaces, config, prechecked=True)


def ensure_networks(config, name, storage):
    before = set(owned_network_records(storage, name))
    _, host_record = host_bridge_files(storage, name)
    already_owned_host = os.path.lexists(host_record)
    try:
        provision_networks(config, name, storage)
    except (ValueError, OSError, subprocess.SubprocessError, KeyboardInterrupt):
        try:
            new_records = [path for path in owned_network_records(storage, name) if path not in before]
            remove_networks(storage, name, records=new_records, restore_host=not already_owned_host)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            print(f"Network rollback incomplete: {error}\nRun network-destroy after resolving it.", file=sys.stderr)
        raise


def remove_networks(storage, name, *, records=None, restore_host=True):
    prefix = network_record(storage, name, "").name
    if records is None:
        records = owned_network_records(storage, name)
    for record in records:
        network = checked_name(record.name.removeprefix(prefix), "managed network")
        network_uuid = read_state(record)
        if network_uuid in network_list("--all", "--uuid"):
            info = virsh_info("net-info", network_uuid)
            if info.get("Name") != network:
                raise ConfigError(f"Recorded network UUID does not belong to {network}")
            external = [*VIRSH, "net-dumpxml", "--xpath", "/network[forward/@mode='bridge']/name", network_uuid]
            bridge = None
            if not run(external, capture=True).stdout.strip():
                bridge = checked_name(info.get("Bridge"), "managed bridge", limit=15)
            network_references(network, bridge)
            if info.get("Active") == "yes":
                ports = run([*VIRSH, "net-port-list", "--uuid", network_uuid], capture=True)
                if ports.stdout.strip():
                    raise ConfigError(f"Libvirt network {network} still has attached ports")
                run([*VIRSH, "net-destroy", network_uuid])
            run([*VIRSH, "net-undefine", network_uuid])
        elif network in network_list("--all", "--name"):
            raise ConfigError(f"A different network now uses {network}; preserving the installer record")
        record.unlink()
    if restore_host:
        restore_host_bridge(storage, name)


def network_status(config, name, storage):
    defined = set(network_list("--all", "--name"))
    for entry in parse_interfaces(config.get("interfaces")):
        network = entry["libvirt_network"]
        record = network_record(storage, name, network)
        if network in defined:
            info = virsh_info("net-info", network)
            print(f"{entry['role']}: {network}, active={info.get('Active', 'unknown')}, "
                  f"autostart={info.get('Autostart', 'unknown')}, bridge={info.get('Bridge', '-')}, "
                  f"installer record={'yes' if record.exists() else 'no'}")
        else:
            print(f"{entry['role']}: {network} absent")
    path, record = host_bridge_files(storage, name)
    if os.path.lexists(record):
        print(f"Installer-managed Netplan file: {path}")


HOST_NETWORK_REPORT = (
    ("Host interfaces and IP addresses", ["ip", "address", "show"]),
    ("Bridge ports", ["bridge", "link", "show"]),
    ("Bridge VLANs", ["bridge", "vlan", "show"]),
    ("IPv4 routing rules", ["ip", "-4", "rule", "show"]),
    ("IPv4 routes", ["ip", "-4", "route", "show", "table", "all"]),
    ("IPv6 routing rules", ["ip", "-6", "rule", "show"]),
    ("IPv6 routes", ["ip", "-6", "route", "show", "table", "all"]),
    ("Host DNS configuration", ["resolvectl", "status"]),
)


def report_section(title, command):
    print(f"\n=== {title} ===")
    try:
        output = run(command, capture=True).stdout.strip()
    except subprocess.CalledProcessError as error:
        print(f"Unavailable: {(error.stderr or str(error)).strip()}")
        return None
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"Unavailable: {error}")
        return None
    print(output or "(none)")
    return output


def network_report(interfaces):
    yield from HOST_NETWORK_REPORT
    yield "IPv4 neighbors (ARP)", ["ip", "-4", "neigh", "show"]
    yield "Bridge forwarding database", ["bridge", "fdb", "show"]
    yield "IPv4 forwarding", ["sysctl", "net.ipv4.ip_forward"]
    lan = next(entry for entry in interfaces if entry["role"] == "lan1")
    for device in ("all", lan["linux_bridge"], lan["host_bridge_port"]):
        yield f"IPv4 settings for {device}", ["sysctl", *(
            f"net/ipv4/conf/{device}/{key}" for key in
            ("forwarding", "proxy_arp", "send_redirects", "accept_redirects", "rp_filter"))]


def network_show(config, name):
    interfaces = parse_interfaces(config.get("interfaces"))
    roles = {entry["libvirt_network"]: entry["role"] for entry in interfaces}
    print("=== Configured vSocket networks ===")
    print(yaml.safe_dump(config["interfaces"], sort_keys=False).rstrip())
    if settings := seed_network_settings(config):
        print("\n=== Configured first-boot vSocket IP settings ===")
        print(yaml.safe_dump(settings, sort_keys=False).rstrip())

    warn_dhcp_clients(interfaces[1]["host_bridge_port"])
    for title, command in network_report(interfaces):
        report_section(title, command)

    defined = report_section("Defined libvirt networks", [*VIRSH, "net-list", "--all", "--name"])
    if defined is not None:
        names = set(listed_values(defined))
        absent = set(roles) - names
        if absent:
            print(f"Configured networks missing from libvirt: {', '.join(sorted(absent))}")
        active_output = report_section("Active libvirt networks", [*VIRSH, "net-list", "--name"])
        active = set(listed_values(active_output)) if active_output is not None else None
        for network in sorted(names):
            label = f"{roles[network]} ({network})" if network in roles else network
            report_section(f"{label} status", [*VIRSH, "net-info", "--network", network])
            report_section(f"{label} network definition", [*VIRSH, "net-dumpxml", "--network", network])
            if active is None or network in active:
                report_section(f"{label} DHCP leases", [*VIRSH, "net-dhcp-leases", "--network", network])
            else:
                print(f"{label}: DHCP leases skipped because the network is inactive.")

    if name in guest_list("--all", "--name"):
        active = name in guest_list("--name")
        command = [*VIRSH, "domiflist", name]
        if not active:
            command.append("--inactive")
        report_section(f"{name} NICs and MAC addresses", command)
        if active:
            report_section(f"{name} IPs from libvirt DHCP leases",
                           [*VIRSH, "domifaddr", name, "--source", "lease", "--full"])
    else:
        print(f"\n{name}: VM is not defined in libvirt.")

    print("\nDHCP lease output covers libvirt DHCP. For external DHCP or static guest IPs, "
          "check the DHCP server or the guest configuration.")


def preview_network_show(config, name):
    interfaces = parse_interfaces(config.get("interfaces"))
    for _, command in network_report(interfaces):
        print_command(command)
    print_command([*VIRSH, "net-list", "--all", "--name"])
    print_command([*VIRSH, "net-list", "--name"])
    print("# For each defined libvirt network:")
    print_command([*VIRSH, "net-info", "--network", "<network>"])
    print_command([*VIRSH, "net-dumpxml", "--network", "<network>"])
    print("# For each active libvirt network:")
    print_command([*VIRSH, "net-dhcp-leases", "--network", "<network>"])
    print_command([*VIRSH, "list", "--all", "--name"])
    print("# If the vSocket is defined, check whether it is active and list its NICs.")
    print_command([*VIRSH, "list", "--name"])
    print_command([*VIRSH, "domiflist", name])
    print("# Use --inactive for a stopped vSocket. For a running vSocket:")
    print_command([*VIRSH, "domifaddr", name, "--source", "lease", "--full"])


def status(name, state):
    if name not in guest_list("--all", "--name"):
        print(f"{name}: absent")
    else:
        info = virsh_info("dominfo", name)
        for field in ("Name", "UUID", "State", "Autostart"):
            print(f"{field}: {info.get(field, 'unknown')}")
    if os.path.lexists(state):
        print(f"Installer record: {state}")


def console_command(log):
    if log is None:
        raise ConfigError("Set console_log.enable to true in the YAML file to follow the console log")
    return ["tail", "-f", "--", str(log)]


def show_console(log, options):
    tail = console_command(log)
    try:
        details = log_stat(log)
    except PermissionError:
        if os.geteuid() != 0:
            elevate(options, "console")
            return
        raise
    if details is None:
        raise ConfigError(f"Console log does not exist yet: {log}")
    if os.geteuid() != 0 and not os.access(log, os.R_OK):
        elevate(options, "console")
        return
    os.execvp(tail[0], tail)


def print_command(args):
    print(shlex.join(args))


def preview_networks(config):
    interfaces = parse_interfaces(config.get("interfaces"))
    print("# Inspect visible DHCP clients in /proc for possible LAN port leases.")
    for item in seed_network_settings(config):
        if item["name"] == "LAN1" and item["addressing_type"] == "Static":
            print_command(["ip", "-j", "-4", "address", "show"])
            if "expected_host_bridge_ipv4" in interfaces[1]:
                print_command(["ip", "-j", "-4", "route", "get", item["address"]])
    if "expected_host_bridge_ipv4" in interfaces[1]:
        print_command(["ip", "-j", "-4", "route", "show", "table", "main"])
    print_command([*VIRSH, "net-list", "--all", "--name"])
    for entry in interfaces:
        print_command([*VIRSH, "net-info", entry["libvirt_network"]])
        print_command(forwarding_command(entry))


def preview_network_create(config, name, storage):
    interfaces = parse_interfaces(config.get("interfaces"))
    lan = next(entry for entry in interfaces if entry["role"] == "lan1")
    path, record = host_bridge_files(storage, name)
    print(f"# If {lan['linux_bridge']} is missing, record ownership in {record} and "
          f"write {path} after checking host routes and addresses.")
    for family in ("-4", "-6"):
        print_command(["ip", "-j", family, "route", "show", "table", "all", "default"])
    print_command(["netplan", "get", "bridges"])
    print_command(["ip", "-j", "address", "show", "dev", lan["host_bridge_port"]])
    print_command(["netplan", "generate"])
    print_command(["netplan", "apply"])
    print("# Validate the live host attachment and libvirt forwarding.")
    preview_networks(config)
    for entry in interfaces:
        network = entry["libvirt_network"]
        identifier = str(uuid.uuid4())
        file = f"/tmp/<network-definition>/{network}.xml"
        print(f"# If {network} is absent, define it using the following XML (illustrative UUID).")
        print(network_xml(entry, identifier).strip())
        print_command([*VIRSH, "net-define", "--validate", file])
        print_command([*VIRSH, "net-start", identifier])
        print_command([*VIRSH, "net-autostart", identifier])


def preview_network_destroy(config, name, storage):
    print("# Resolve installer records and check active ports and VM configurations before deletion.")
    print_command([*VIRSH, "net-list", "--all", "--uuid"])
    print_command([*VIRSH, "list", "--all", "--uuid"])
    for entry in parse_interfaces(config.get("interfaces")):
        record = network_record(storage, name, entry["libvirt_network"])
        print(f"# Only if the installer owns the network recorded in {record}:")
        identifier = "<recorded-network-uuid>"
        print_command([*VIRSH, "net-info", identifier])
        print_command([*VIRSH, "net-port-list", "--uuid", identifier])
        print_command([*VIRSH, "net-destroy", identifier])
        print_command([*VIRSH, "net-undefine", identifier])
    path, record = host_bridge_files(storage, name)
    print(f"# If {record} owns the unchanged file {path}, "
          "restore the prior host configuration after checking bridge dependencies.")
    print_command(["rm", "-f", "--", str(path)])
    print_command(["netplan", "generate"])
    print_command(["ip", "link", "delete", "dev", "<recorded-host-bridge>", "type", "bridge"])
    print_command(["netplan", "apply"])


def preview(action, config, name, storage, state, force, xml_preview):
    if action == "console":
        print_command(console_command(log_path(config)))
    elif action == "check-network":
        preview_networks(config)
    elif action == "network-show":
        preview_network_show(config, name)
    elif action == "network-status":
        print_command([*VIRSH, "net-list", "--all", "--name"])
        for entry in parse_interfaces(config.get("interfaces")):
            print_command([*VIRSH, "net-info", entry["libvirt_network"]])
    elif action == "network-create":
        preview_network_create(config, name, storage)
    elif action == "network-destroy":
        preview_network_destroy(config, name, storage)
    elif action == "status":
        print_command([*VIRSH, "list", "--all", "--name"])
        print("# If the VM exists:")
        print_command([*VIRSH, "dominfo", name])
    elif action == "create":
        log = log_path(config)
        print_command([*VIRSH, "list", "--all", "--name"])
        if xml_preview:
            preview_networks(config)
        else:
            preview_network_create(config, name, storage)
        source = absolute_path(config.get("image_source"), "image_source")
        print_command(image_info_command(source))
        if xml_preview:
            domain_uuid = str(uuid.uuid4())
            directory = Path("/tmp/<dry-run-directory>")
            disk, seed = directory / "vsocket.qcow2", directory / "seed.iso"
            print("# Prepare temporary preview media from the YAML settings.")
            print_command(["qemu-img", "create", "-f", "qcow2", str(disk), "1M"])
            print_command(seed_command(seed, Path("/tmp/<private-directory>/user-data")))
            print_command(pool_create_command(domain_uuid, directory))
            print_command([*install_command(config, name, log, disk, seed, domain_uuid=domain_uuid),
                           "--dry-run", "--print-xml"])
            print_command(pool_destroy_command(domain_uuid))
            return
        domain_uuid = str(uuid.uuid4())
        directory = deployment_dir(storage, name, domain_uuid)
        disk, seed = directory / "vsocket.qcow2", directory / "seed.iso"
        print(f"# After validation, record an installer UUID at {state}. The UUID below is illustrative.")
        print_command(["mkdir", "-m", "700", "--", str(directory)])
        print_command(copy_image_command(source, disk))
        print("# Write user-data privately from the serial and seed network settings in config.yaml.")
        print_command(seed_command(seed, Path("/tmp/<private-directory>/user-data")))
        print_command(["chmod", "600", "--", str(disk), str(seed)])
        print_command(["chmod", "711", "--", str(directory)])
        if log:
            print(f"# Refuse creation if console log {log} already exists.")
        print_command(pool_create_command(domain_uuid, directory))
        print_command(install_command(config, name, log, disk, seed, domain_uuid=domain_uuid))
        print_command(pool_destroy_command(domain_uuid))
        print_command([*VIRSH, "dominfo", domain_uuid])
    elif action == "destroy":
        print_command([*VIRSH, "list", "--all", "--name"])
        try:
            domain_uuid = read_state(state)
        except (FileNotFoundError, PermissionError):
            domain_uuid = "<recorded-uuid>"
        print(f"# With a valid installer record at {state}:")
        print_command([*VIRSH, "list", "--all", "--uuid"])
        print("# If that UUID is defined, verify its name and check whether it is active.")
        print_command([*VIRSH, "domname", domain_uuid])
        print_command([*VIRSH, "list", "--uuid"])
        print("# If active:")
        print_command(stop_command(domain_uuid, force))
        print("# Check that the VM stopped. Graceful shutdown may require repeated checks.")
        print_command([*VIRSH, "list", "--uuid"])
        print("# If still defined and inactive:")
        print_command(undefine_command(domain_uuid))
        print("# Verify the UUID is absent before removing the installer-owned files.")
        print_command([*VIRSH, "list", "--all", "--uuid"])
        print_command([*VIRSH, "pool-list", "--name"])
        print("# If the installer’s transient storage pool is still active:")
        print_command(pool_destroy_command(domain_uuid))
        directory = deployment_dir(storage, name, domain_uuid)
        print_command(["rm", "-f", "--", str(directory / "vsocket.qcow2"), str(directory / "seed.iso")])
        print("# If the deployment directory exists:")
        print_command(["rmdir", "--", str(directory)])
        print_command(["rm", "-f", "--", str(directory) + ".qcow2", str(state)])
        preview_network_destroy(config, name, storage)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", nargs="?", choices=("create", "destroy", "status", "check-network", *NETWORK_ACTIONS))
    parser.add_argument("--force", action="store_true", help="power off an active VM during destroy")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="YAML file (default: beside this script)")
    parser.add_argument("--show-commands", action="store_true", help="print the command plan without running commands")
    parser.add_argument("--dry-run", action="store_true", help="for create, validate on this host and print XML")
    parser.add_argument("-console", "--console", action="store_true", help="follow the console log with tail -f")
    options = parser.parse_args()
    action = "console" if options.console else options.action
    if options.console and options.action:
        parser.error("-console is a standalone action")
    if not action:
        parser.error("choose a VM or network action, or -console")
    if options.force and action != "destroy":
        parser.error("--force requires destroy")
    if options.dry_run and action != "create":
        parser.error("--dry-run requires create")

    try:
        config = read_config(options.config)
        name = checked_name(config["name"], "name")
        if not options.show_commands and action in PRIVILEGED_ACTIONS and os.geteuid() != 0:
            elevate(options, action)
            return 0

        storage = absolute_path(config.get("storage_dir", DEFAULT_STORAGE), "storage_dir")
        if action in PRIVILEGED_ACTIONS:
            storage = storage.resolve()
        state = storage / f".{name}.cato-installer"
        if options.show_commands:
            if action in PRIVILEGED_ACTIONS and os.geteuid() != 0:
                print("# The script first requests sudo, then runs the plan below.")
                print_command(elevated_command(options, action))
            elif action == "console" and os.geteuid() != 0:
                print("# If the log requires elevated access:")
                print_command(elevated_command(options, action))
                print("# The console viewer then runs:")
            elif os.geteuid() != 0:
                print("# Read-only libvirt commands retry with sudo if access is denied.")
            preview(action, config, name, storage, state, options.force, options.dry_run)
        elif action == "console":
            show_console(log_path(config), options)
        elif action == "check-network":
            validate_networks(parse_interfaces(config.get("interfaces")), config)
        elif action == "status":
            status(name, state)
        elif action == "network-status":
            network_status(config, name, storage)
        elif action == "network-show":
            network_show(config, name)
        elif options.dry_run:
            log = log_path(config)
            source, user_data = media_config(config)
            validate_install(config, name, log, source)
            print(f"XML preview uses temporary media paths. Create stages both files under {storage}.",
                  file=sys.stderr)
            domain_uuid = str(uuid.uuid4())
            with TemporaryDirectory(prefix="cato-preview-") as temporary:
                directory = Path(temporary)
                disk, seed = directory / "vsocket.qcow2", directory / "seed.iso"
                args = install_command(config, name, log, disk, seed, domain_uuid=domain_uuid)
                run(["qemu-img", "create", "-f", "qcow2", str(disk), "1M"])
                generate_seed(seed, user_data)
                with staging_pool(domain_uuid, directory):
                    run([*args, "--dry-run", "--print-xml"])
        else:
            with storage_lock(storage):
                if action == "destroy":
                    destroy_socket(name, storage, state, options.force)
                    remove_networks(storage, name)
                elif action == "network-create":
                    ensure_networks(config, name, storage)
                elif action == "network-destroy":
                    remove_networks(storage, name)
                else:
                    create_socket(config, name, log_path(config), storage, state)
                    print(f"View the console: {shlex.join(['python3', sys.argv[0], '--config', str(options.config), '-console'])}")
        return 0
    except subprocess.CalledProcessError as error:
        print(f"Error: {shlex.join(error.cmd)} exited with status {error.returncode}", file=sys.stderr)
        if error.stderr:
            print(error.stderr.strip(), file=sys.stderr)
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    except (ValueError, OSError, yaml.YAMLError, subprocess.TimeoutExpired) as error:
        print(f"Error: {error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
