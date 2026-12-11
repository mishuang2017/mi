#!/usr/local/bin/drgn -k
"""
Dump mlx5 LAG internals (physical-port LAG, virt-LAG / nested-eswitch MPESW,
shared-FDB, Socket-Direct) for all LAG groups on the host.

Usage:
  sudo /images/cmi/mi/drgn/lag_dump.py [TARGET]
  sudo /images/cmi/mi/drgn/lag_dump.py 0000:08:00.2
  sudo /images/cmi/mi/drgn/lag_dump.py enp8s0f0v0
  sudo /images/cmi/mi/drgn/lag_dump.py --active
  sudo /images/cmi/mi/drgn/lag_dump.py --virt -v

TARGET may be a PCI BDF (e.g. 0000:08:00.2), a netdev name (e.g. enp8s0f0v0),
or a struct mlx5_lag hex address. With no TARGET, dumps every LAG group.
"""

import argparse
import os
import sys

import drgn
from drgn import FaultError, Object, cast, container_of
from drgn.helpers.linux import list_for_each_entry, xa_for_each
from drgn.helpers.linux.xarray import _xa_is_node


def _has_type(p, name):
    try:
        p.type(name)
        return True
    except LookupError:
        return False


def _find_module_ko(mod_name):
    rel = os.uname().release
    base = f"/lib/modules/{rel}"
    for sub in ("updates", "extra", "kernel"):
        root = os.path.join(base, sub)
        if not os.path.isdir(root):
            continue
        for dirpath, _, filenames in os.walk(root):
            for fn in filenames:
                if fn == f"{mod_name}.ko":
                    return os.path.join(dirpath, fn)
    return None


def init_program(force_symbols=False):
    p = globals().get("prog")
    if p is None:
        p = drgn.program_from_kernel()

    if not force_symbols and _has_type(p, "struct mlx5_lag"):
        return p

    vmlinux = os.environ.get("VMLINUX", "/images/cmi/linux/vmlinux")
    if not force_symbols and os.path.exists(vmlinux):
        try:
            p.load_debug_info([vmlinux], default=True, main=True)
        except drgn.MissingDebugInfoError:
            pass
        if _has_type(p, "struct mlx5_lag"):
            return p

    if not os.path.exists(vmlinux):
        sys.exit(f"ERROR: mlx5_lag symbols unavailable and {vmlinux} not found (set VMLINUX=)")

    print(
        f"WARNING: build-ID mismatch for {vmlinux} (kernel rebuilt without reboot?); "
        "force-loading debug symbols",
        file=sys.stderr,
    )
    p = drgn.program_from_kernel()
    p.create_loaded_modules()
    p.main_module().try_file(vmlinux, force=True)
    try:
        p.load_default_debug_info()
    except drgn.MissingDebugInfoError:
        pass
    for m in p.modules():
        if m.name in ("mlx5_core", "mlx5_ib") and m.debug_file_status != drgn.ModuleFileStatus.HAVE:
            ko = _find_module_ko(m.name)
            if ko:
                m.try_file(ko, force=True)
    if not _has_type(p, "struct mlx5_lag"):
        sys.exit("ERROR: failed to load struct mlx5_lag debug info")
    return p


P = None
LITTLE = True
_IFC_CACHE = {}


def const_val(name, default=None):
    try:
        return int(P[name].value_())
    except Exception:
        return default


def enum_map(prefix, names):
    out = {}
    for n in names:
        v = const_val(prefix + n)
        if v is not None:
            out[v] = n
    return out


def bit_names(mask, names_by_bit):
    out = []
    for bit, name in sorted(names_by_bit.items()):
        if mask & (1 << bit):
            out.append(name)
    known = sum(1 << b for b in names_by_bit)
    rem = mask & ~known
    if rem:
        out.append(f"0x{rem:x}")
    return "|".join(out) if out else "none"


def sym_name(addr):
    if not addr:
        return "NULL"
    try:
        return P.symbol(addr).name
    except Exception:
        return f"{addr:#x}"


def dev_name(mdev):
    try:
        return mdev.device.kobj.name.string_().decode()
    except Exception:
        return f"mdev@{mdev.value_():#x}"


def ifc_field(struct_suffix, dotted_field):
    key = (struct_suffix, dotted_field)
    if key in _IFC_CACHE:
        return _IFC_CACHE[key]
    t = P.type(f"struct mlx5_ifc_{struct_suffix}_bits")
    total_bits = 0
    parts = dotted_field.split(".")
    for i, part in enumerate(parts):
        found = None
        for m in t.members:
            if m.name == part:
                found = m
                break
        if found is None:
            _IFC_CACHE[key] = None
            return None
        total_bits += found.bit_offset // 8
        if i == len(parts) - 1:
            res = (total_bits, drgn.sizeof(found.type))
            _IFC_CACHE[key] = res
            return res
        t = found.type
    _IFC_CACHE[key] = None
    return None


def mlx5_get_bits(buf_addr, bit_off, bit_sz):
    dw = bit_off // 32
    rem = bit_off & 0x1F
    if rem + bit_sz <= 32:
        raw = P.read(buf_addr + dw * 4, 4)
        val = int.from_bytes(raw, "big")
        return (val >> (32 - bit_sz - rem)) & ((1 << bit_sz) - 1)
    raw = P.read(buf_addr + dw * 4, 8)
    val = int.from_bytes(raw, "big")
    return (val >> (64 - bit_sz - rem)) & ((1 << bit_sz) - 1)


def read_cap(mdev, cap_idx, struct_suffix, field, fallback=None):
    try:
        hca = mdev.caps.hca[cap_idx]
        if not hca.value_():
            return None
        cur_addr = hca.cur.address_of_().value_()
    except Exception:
        return None
    pos = ifc_field(struct_suffix, field)
    if pos is not None:
        return mlx5_get_bits(cur_addr, pos[0], pos[1])
    if fallback is not None:
        dword_byte_off, bit_in_dw, width = fallback
        raw = P.read(cur_addr + dword_byte_off, 4)
        val = int.from_bytes(raw, "big")
        return (val >> bit_in_dw) & ((1 << width) - 1)
    return None


def dev_vhca_id(mdev):
    v = read_cap(mdev, 0, "cmd_hca_cap", "vhca_id")
    return -1 if v is None else v


def dev_index(mdev):
    native = read_cap(mdev, 0, "cmd_hca_cap", "native_port_num") or 0
    max_ports = const_val("MLX5_MAX_PORTS", 4)
    if 1 <= native <= max_ports:
        return native - 1
    try:
        return int(mdev.pdev.devfn.value_()) & 0x7
    except Exception:
        return -1


def dev_tiebreak(mdev):
    try:
        ct = int(mdev.coredev_type.value_())
        if ct == const_val("MLX5_COREDEV_SF", -99):
            return int(mdev.priv.sf_dev_table.value_())
        pdev = mdev.pdev
        try:
            dom = int(pdev.bus.domain_nr.value_())
        except AttributeError:
            dom = int(cast("struct pci_sysdata *", pdev.bus.sysdata).domain.value_())
        devid = (int(pdev.bus.number.value_()) << 8) | int(pdev.devfn.value_())
        return (dom << 16) | devid
    except Exception:
        return -1


def xa_get_mark(xa, target_idx, mark_bit):
    entry = xa.xa_head.read_()
    ev = entry.value_()
    if ev == 0:
        return False
    if not _xa_is_node(ev):
        if target_idx != 0:
            return False
        gfp_shift = const_val("___GFP_LAST_BIT", 26)
        return bool(int(xa.xa_flags.value_()) & ((1 << gfp_shift) << mark_bit))

    node_type = P.type("struct xa_node *")
    node = Object(P, node_type, ev - 2)
    while True:
        shift = int(node.shift.value_())
        slot = (target_idx >> shift) & 0x3F
        if shift == 0:
            word = int(node.marks[mark_bit][0].value_())
            return bool((word >> slot) & 1)
        child = node.slots[slot].read_().value_()
        if not _xa_is_node(child):
            return False
        node = Object(P, node_type, child - 2)


def get_lag_members_xa(ldev):
    for field in ("fns", "funcs", "pfs"):
        try:
            return field, getattr(ldev, field)
        except AttributeError:
            continue
    raise AttributeError("struct mlx5_lag has none of fns/funcs/pfs")


def cast_lag_fn(addr):
    for tname in ("struct lag_fn", "struct lag_func"):
        if _has_type(P, tname):
            return Object(P, tname, address=addr)
    raise LookupError("neither struct lag_fn nor struct lag_func found")


def get_uplink_netdev_name(mdev):
    try:
        nd = mdev.mlx5e_res.uplink_netdev
        if nd.value_():
            return nd.name.string_().decode()
    except Exception:
        pass
    try:
        esw = mdev.priv.eswitch
        if esw.value_():
            for vnum, rp in xa_for_each(esw.offloads.vport_reps.address_of_()):
                if (int(vnum) & 0xFFFF) == 0xFFFF:
                    rep = cast("struct mlx5_eswitch_rep *", rp)
                    ep = rep.rep_data[0].priv
                    if ep.value_():
                        rpriv = cast("struct mlx5e_rep_priv *", ep)
                        if rpriv.netdev.value_():
                            return rpriv.netdev.name.string_().decode()
    except Exception:
        pass
    return "-"


def decode_sw_guid(comp):
    key = bytes(comp.key.key.buf.to_bytes_())
    fw = int.from_bytes(key[:8], "little" if LITTLE else "big")
    lb, vf, sf = key[8], key[9], key[10]
    n = len(key)
    while n > 8 and key[n - 1] == 0:
        n -= 1
    return f"{fw:016x}|lb={lb:02x}|vf={vf}|sf={sf} (raw {key[:n].hex()})"


def vport_label(num):
    num &= 0xFFFF
    return {0x0: "HOST_PF", 0xFFFE: "ECPF", 0xFFFF: "UPLINK"}.get(num, f"VF/SF(0x{num:x})")


def decode_fte_match(fte, fg):
    parts = []
    mce = int(fg.mask.match_criteria_enable.value_()) if fg else 0
    if mce == 0:
        return "MATCH-ALL"

    val_addr = fte.val.address_of_().value_()
    mask_addr = fg.mask.match_criteria.address_of_().value_()

    for bit, label, flds in (
        (
            0x4,
            "misc",
            (
                ("source_port", "misc_parameters.source_port"),
                ("src_vhca", "misc_parameters.source_eswitch_owner_vhca_id"),
            ),
        ),
        (
            0x8,
            "misc2",
            (("reg_c_0", "misc_parameters_2.metadata_reg_c_0"),),
        ),
    ):
        if not (mce & bit):
            continue
        for short, fld in flds:
            pos = ifc_field("fte_match_param", fld)
            if pos is None:
                continue
            m = mlx5_get_bits(mask_addr, pos[0], pos[1])
            if m:
                v = mlx5_get_bits(val_addr, pos[0], pos[1])
                parts.append(f"{short}=0x{v:x}/0x{m:x}")
    if not parts:
        parts.append(f"criteria_enable=0x{mce:x}")
    return ", ".join(parts)


def decode_flow_dest(rule, vhca_to_pci):
    d = rule.dest_attr
    t = int(d.type.value_())
    if t == const_val("MLX5_FLOW_DESTINATION_TYPE_VPORT", 2):
        vp = int(d.vport.num.value_())
        vhca = int(d.vport.vhca_id.value_())
        fl = int(d.vport.flags.value_())
        if fl & 1:
            who = vhca_to_pci.get(vhca, "?")
            return f"VPORT 0x{vp:x} vhca={vhca} ({who})"
        return f"VPORT 0x{vp:x}"
    if t == const_val("MLX5_FLOW_DESTINATION_TYPE_VHCA_RX", 9):
        vhca = int(d.vhca.id.value_())
        who = vhca_to_pci.get(vhca, "?")
        return f"VHCA_RX vhca={vhca} ({who})"
    if t == const_val("MLX5_FLOW_DESTINATION_TYPE_FLOW_TABLE", 1):
        ft = d.ft
        return f"FT {ft.value_():#x} (id=0x{int(ft.id.value_()):x})"
    return f"dest_type={d.type}"


def format_flow_rule(fh, vhca_to_pci, regc0_to_src=None):
    try:
        r = fh.rule[0]
        fte = container_of(r.node.parent, "struct fs_fte", "node")
        fg = container_of(fte.node.parent, "struct mlx5_flow_group", "node")
        match_s = decode_fte_match(fte, fg)
        # Annotate reg_c_0 if we know which member/vport stamps it.
        if regc0_to_src and "reg_c_0=" in match_s:
            pos = ifc_field("fte_match_param", "misc_parameters_2.metadata_reg_c_0")
            if pos:
                v = mlx5_get_bits(fte.val.address_of_().value_(), pos[0], pos[1])
                src = regc0_to_src.get(v)
                if src:
                    match_s += f" [{src}]"
        dest_s = decode_flow_dest(r, vhca_to_pci)
        act = int(fte.act_dests.action.action.value_())
        return f"fh={fh.value_():#x} match({match_s}) -> {dest_s} (act=0x{act:x})"
    except Exception as e:
        return f"fh={fh.value_():#x} <decode err: {e}>"


def collect_devices():
    mdevs = []
    seen = set()
    try:
        for devc in list_for_each_entry(
            "struct mlx5_devcom_dev", P["devcom_dev_list"].address_of_(), "list"
        ):
            mdev = devc.dev
            addr = mdev.value_()
            if addr and addr not in seen:
                seen.add(addr)
                mdevs.append(mdev)
    except Exception:
        pass

    try:
        for _, dl_ptr in xa_for_each(P["devlinks"].address_of_()):
            dl = Object(P, "struct devlink", address=dl_ptr.value_())
            ops = sym_name(dl.ops.value_())
            if ops != "mlx5_devlink_ops":
                continue
            mdev = Object(P, "struct mlx5_core_dev", address=dl.priv.address_of_().value_()).address_of_()
            addr = mdev.value_()
            if addr and addr not in seen:
                seen.add(addr)
                mdevs.append(mdev)
    except Exception:
        pass
    return mdevs


def get_adevs(mdev):
    out = []
    try:
        n = len(P["mlx5_adev_devices"])
    except Exception:
        n = 16
    try:
        arr = mdev.priv.adev
        if not arr.value_():
            return out
        for i in range(n):
            a = arr[i]
            if not a.value_():
                continue
            aname = a.adev.dev.kobj.name.string_().decode()
            drv = a.adev.dev.driver
            dname = drv.name.string_().decode() if drv.value_() else "unbound"
            out.append(f"{aname}({dname})")
    except Exception:
        pass
    return out


def get_esw_vport(esw, target_vport):
    for vnum, vp in xa_for_each(esw.vports.address_of_()):
        if (int(vnum) & 0xFFFF) == (target_vport & 0xFFFF):
            return cast("struct mlx5_vport *", vp)
    return None


def find_bond_ibdevs(members):
    found = {}
    has_ib = _has_type(P, "struct mlx5_ib_dev")
    for m in members:
        esw = m["mdev"].priv.eswitch
        if not esw.value_():
            continue
        try:
            for _, rp in xa_for_each(esw.offloads.vport_reps.address_of_()):
                rep = cast("struct mlx5_eswitch_rep *", rp)
                ibp = rep.rep_data[1].priv.value_()
                if ibp and ibp not in found:
                    found[ibp] = Object(P, "struct mlx5_ib_dev", address=ibp) if has_ib else ibp
        except Exception:
            pass
    return found


def dump_lag(ldev, all_mdevs_vhca, verbose=False):
    XA_MARK_MASTER = 1
    XA_MARK_PORT = 2

    coredev_names = enum_map("MLX5_COREDEV_", ("PF", "VF", "SF"))
    mode_flag_names = {
        0: "HASH_BASED",
        1: "SHARED_FDB",
        2: "FDB_SEL_MODE_NATIVE",
    }
    state_flag_names = {0: "NDEVS_READY"}
    priv_flag_names = {
        0: "DISABLE_IB_ADEV",
        1: "DISABLE_ALL_ADEV",
        2: "DETACH",
        3: "SWITCH_LEGACY",
    }
    esw_flag_names = {
        0: "VPORT_MATCH_METADATA",
        1: "REG_C1_LOOPBACK_ENABLED",
        2: "VPORT_ACL_NS_CREATED",
    }
    rep_state_names = {0: "UNREG", 1: "REG", 2: "LOADED"}
    user_pref_names = {0: "unset", 1: "queue_affinity", 2: "hash", 3: "multiport_esw"}

    mode_val = int(ldev.mode.value_())
    mode_str = str(ldev.mode).split(")")[-1]
    mode_flags = int(ldev.mode_flags.value_())
    state_flags = int(ldev.state_flags.value_())
    ports = int(ldev.ports.value_())
    buckets = int(ldev.buckets.value_())
    try:
        max_fns = int(ldev.max_fns.value_())
    except AttributeError:
        max_fns = ports
    try:
        virt_lag = bool(ldev.virt_lag.value_())
    except AttributeError:
        virt_lag = False
    refcnt = int(ldev.ref.refcount.refs.counter.value_())
    mcip = int(ldev.mode_changes_in_progress.value_())

    if mode_flags & (1 << 0):
        psel_mode = "hash (PORT_SELECT_FT)"
    elif mode_val == const_val("MLX5_LAG_MODE_MPESW", 4):
        psel_mode = "mpesw (PORT_SELECT_MPESW)"
    else:
        psel_mode = "queue_affinity"

    xa_field, members_xa = get_lag_members_xa(ldev)

    # Gather members from xarray
    members = []
    master_xa_idx = -1
    for xa_idx, ent in xa_for_each(members_xa.address_of_()):
        xa_idx = int(xa_idx)
        fn = cast_lag_fn(ent.value_())
        mdev = fn.dev
        is_master = xa_get_mark(members_xa, xa_idx, XA_MARK_MASTER)
        is_port = xa_get_mark(members_xa, xa_idx, XA_MARK_PORT)
        if is_master:
            master_xa_idx = xa_idx
        try:
            gid = int(fn.group_id.value_())
            sd_fdb = bool(fn.sd_fdb_active.value_())
        except AttributeError:
            gid, sd_fdb = 0, False
        try:
            umode = int(fn.user_mode.value_())
        except AttributeError:
            umode = None
        members.append(
            {
                "xa_idx": xa_idx,
                "fn": fn,
                "mdev": mdev,
                "pci": dev_name(mdev),
                "type": coredev_names.get(int(mdev.coredev_type.value_()), "?"),
                "vhca_id": dev_vhca_id(mdev),
                "dev_idx": dev_index(mdev),
                "tiebreak": dev_tiebreak(mdev),
                "is_master": is_master,
                "is_port": is_port,
                "group_id": gid,
                "sd_fdb": sd_fdb,
                "user_mode": umode,
                "fn_netdev": fn.netdev.name.string_().decode() if fn.netdev.value_() else "-",
                "uplink_netdev": get_uplink_netdev_name(mdev),
                "priv_flags": int(mdev.priv.flags.value_()),
            }
        )

    # Compute logical sequence (0 = master, then remaining members in xarray order)
    seq_counter = 1 if master_xa_idx >= 0 else 0
    for m in members:
        if m["xa_idx"] == master_xa_idx:
            m["seq"] = 0
        else:
            m["seq"] = seq_counter
            seq_counter += 1

    kind = "VIRT-LAG (nested eswitch, SW-managed)" if virt_lag else "PHYS-LAG (physical ports)"
    active_tag = "ACTIVE" if mode_val != 0 else "INACTIVE"

    print("=" * 96)
    print(f"LAG {ldev.value_():#x}  [{active_tag}]  {kind}")
    print("=" * 96)

    # 1. Core struct mlx5_lag state
    nb_fn = sym_name(ldev.nb.notifier_call.value_())
    print("[1] struct mlx5_lag")
    print(
        f"  mode={mode_str}  port_select_mode={psel_mode}\n"
        f"  mode_flags=0x{mode_flags:x} ({bit_names(mode_flags, mode_flag_names)})  "
        f"state_flags=0x{state_flags:x} ({bit_names(state_flags, state_flag_names)})\n"
        f"  virt_lag={int(virt_lag)}  ports={ports}  max_fns={max_fns}  buckets={buckets}  "
        f"ref={refcnt}  mode_changes_in_progress={mcip}\n"
        f"  netdev_notifier={nb_fn}  members_xa=ldev->{xa_field} ({len(members)} entries)"
    )
    if virt_lag:
        print(
            "  note: virt_lag has ports=0 (VF num_lag_ports=0), no XA_MARK_PORT, no netdev notifier,\n"
            "        and fn->netdev=NULL (iterates with MLX5_LAG_FILTER_ALL; master marked on MPESW enable)"
        )

    # 2. Devcom grouping (HCA_PORTS + ESW_OFFLOADS)
    print("\n[2] Devcom Grouping (HCA_PORTS -> LAG group, ESW_OFFLOADS -> peer eswitches)")
    seen_hca, seen_esw = set(), set()
    for m in members:
        hc = m["mdev"].priv.hca_devcom_comp
        if hc.value_():
            comp = hc.comp
            if comp.value_() not in seen_hca:
                seen_hca.add(comp.value_())
                print(
                    f"  HCA_PORTS    comp={comp.value_():#x} nr_devs={int(comp.nr_devs.value_())} "
                    f"ready={int(comp.ready.value_())} flags=0x{int(comp.key.flags.value_()):x} "
                    f"sw_guid={decode_sw_guid(comp)}"
                )
        esw = m["mdev"].priv.eswitch
        if esw.value_() and esw.devcom.value_():
            comp = esw.devcom.comp
            if comp.value_() not in seen_esw:
                seen_esw.add(comp.value_())
                print(
                    f"  ESW_OFFLOADS comp={comp.value_():#x} nr_devs={int(comp.nr_devs.value_())} "
                    f"ready={int(comp.ready.value_())} flags=0x{int(comp.key.flags.value_()):x} "
                    f"sw_guid={decode_sw_guid(comp)}"
                )
    for m in members:
        esw = m["mdev"].priv.eswitch
        if not esw.value_():
            continue
        peers = []
        for pvid, pe in xa_for_each(esw.paired.address_of_()):
            pesw = cast("struct mlx5_eswitch *", pe)
            peers.append(f"vhca={int(pvid)}({dev_name(pesw.dev)})")
        print(
            f"  esw->paired  {m['pci']} (vhca={m['vhca_id']}): "
            f"num_peers={int(esw.num_peers)} -> {', '.join(peers) if peers else '(none)'}"
        )

    # 3. Members table
    print("\n[3] LAG Members (ldev->" + xa_field + ") & Auxiliary Devices")
    print(
        f"  {'xa':>2} {'seq':>3} {'role':<6} {'mark':<11} {'pci':<13} {'typ':<3} "
        f"{'vhca':>4} {'didx':>4} {'tiebreak':<10} {'fn_nd':<10} {'uplink_nd':<11} {'priv.flags'}"
    )
    print("  " + "-" * 92)
    for m in members:
        role = "MASTER" if m["is_master"] else "SLAVE"
        marks = []
        if m["is_master"]:
            marks.append("MASTER")
        if m["is_port"]:
            marks.append("PORT")
        mark_s = ",".join(marks) if marks else "-"
        tb_s = f"0x{m['tiebreak']:08x}" if m["tiebreak"] >= 0 else "-"
        pfs = bit_names(m["priv_flags"], priv_flag_names)
        print(
            f"  {m['xa_idx']:>2} {m['seq']:>3} {role:<6} {mark_s:<11} {m['pci']:<13} {m['type']:<3} "
            f"{m['vhca_id']:>4} {m['dev_idx']:>4} {tb_s:<10} {m['fn_netdev']:<10} {m['uplink_netdev']:<11} "
            f"0x{m['priv_flags']:x} ({pfs})"
        )
        extras = []
        if m["group_id"] or m["sd_fdb"]:
            extras.append(f"sd_group=0x{m['group_id']:x} sd_fdb_active={int(m['sd_fdb'])}")
        if m["user_mode"] is not None:
            extras.append(f"user_mode={user_pref_names.get(m['user_mode'], m['user_mode'])}")
        if extras:
            print(f"       extra: {', '.join(extras)}")
        adevs = get_adevs(m["mdev"])
        print(f"       adevs: {', '.join(adevs) if adevs else '(none)'}")

    # 4. FW Capabilities Matrix
    MLX5_CAP_GENERAL = const_val("MLX5_CAP_GENERAL", 0)
    MLX5_CAP_ESWITCH = const_val("MLX5_CAP_ESWITCH", 0xB)
    MLX5_CAP_GENERAL_2 = const_val("MLX5_CAP_GENERAL_2", 0x20)
    MLX5_CAP_PORT_SELECTION = const_val("MLX5_CAP_PORT_SELECTION", 0x25)

    cap_specs = [
        ("vport_group_manager", MLX5_CAP_GENERAL, "cmd_hca_cap", "vport_group_manager", None),
        ("eswitch_manager", MLX5_CAP_GENERAL, "cmd_hca_cap", "eswitch_manager", None),
        ("multi_uplink_eswitch", MLX5_CAP_GENERAL, "cmd_hca_cap", "multi_uplink_eswitch", None),
        ("lag_master", MLX5_CAP_GENERAL, "cmd_hca_cap", "lag_master", None),
        ("num_lag_ports", MLX5_CAP_GENERAL, "cmd_hca_cap", "num_lag_ports", None),
        ("lag_native_fdb_selection", MLX5_CAP_GENERAL, "cmd_hca_cap", "lag_native_fdb_selection", None),
        ("create_lag_when_not_master_up", MLX5_CAP_GENERAL, "cmd_hca_cap", "create_lag_when_not_master_up", None),
        # cmd_hca_cap_2.local_eswitch: PRM dword 0x10 bit 6 (not always named in mlx5_ifc.h)
        ("cap2.local_eswitch", MLX5_CAP_GENERAL_2, "cmd_hca_cap_2", "local_eswitch", (0x10, 6, 1)),
        ("esw.root_ft_on_other_esw", MLX5_CAP_ESWITCH, "e_switch_cap", "root_ft_on_other_esw", None),
        ("esw.uplink_ingress_acl", MLX5_CAP_ESWITCH, "e_switch_cap", "esw_uplink_ingress_acl", None),
        ("psel.port_select_eswitch", MLX5_CAP_PORT_SELECTION, "port_selection_cap", "port_select_eswitch", None),
        ("psel.port_select_flow_table", MLX5_CAP_PORT_SELECTION, "port_selection_cap", "port_select_flow_table", None),
    ]
    print("\n[4] LAG / Nested-ESW FW Capabilities (mdev->caps.hca[].cur)")
    hdr = f"  {'capability':<32}"
    for m in members:
        hdr += f" | {m['pci']:<14}"
    print(hdr)
    print("  " + "-" * (32 + 17 * len(members)))
    for label, cidx, st, fld, fb in cap_specs:
        row = f"  {label:<32}"
        vals = []
        for m in members:
            v = read_cap(m["mdev"], cidx, st, fld, fb)
            vals.append(v)
            row += f" | {'-' if v is None else str(v):<14}"
        if len(set(vals)) > 1:
            row += "  <-- differs"
        print(row)

    # 5. MPESW uplink metadata & vport ingress ACLs
    regc0_to_src = {}
    pf_md_ptr = ldev.lag_mpesw.pf_metadata
    print("\n[5] E-Switch Vports & MPESW Metadata (ldev->lag_mpesw.pf_metadata[] + ingress ACL)")
    print(f"  pf_metadata array: {pf_md_ptr.value_():#x}" + (" (NULL)" if not pf_md_ptr.value_() else ""))
    for m in members:
        esw = m["mdev"].priv.eswitch
        if not esw.value_():
            print(f"  {m['pci']}: eswitch=NULL")
            continue
        mgr_vp_num = int(esw.manager_vport.value_())
        pf_md = int(pf_md_ptr[m["xa_idx"]].value_()) if pf_md_ptr.value_() else None
        md_s = f"pf_metadata[{m['xa_idx']}]=0x{pf_md:x} (reg_c_0=0x{(pf_md << 16) & 0xffffffff:08x})" if pf_md is not None else "pf_metadata=NULL"
        print(
            f"  {m['pci']} ({'MASTER' if m['is_master'] else 'SLAVE'}, vhca={m['vhca_id']}): "
            f"esw.mode={int(esw.mode)} flags=0x{int(esw.flags):x}({bit_names(int(esw.flags), esw_flag_names)}) "
            f"mgr_vp=0x{mgr_vp_num:x} total_vp={int(esw.total_vports)} enabled_vp={int(esw.enabled_vports)} | {md_s}"
        )
        for vp_num in (mgr_vp_num, 0xFFFF):
            vp = get_esw_vport(esw, vp_num)
            if vp is None:
                continue
            md = int(vp.metadata.value_())
            dmd = int(vp.default_metadata.value_())
            rc0 = (md << 16) & 0xFFFFFFFF
            tag = "UPLINK" if vp_num == 0xFFFF else "MANAGER"
            if md:
                regc0_to_src[rc0] = f"{m['pci']} {tag} vp=0x{vp_num:x}"
            iacl = vp.ingress.acl
            iacl_s = f"ft={iacl.value_():#x}(id=0x{int(iacl.id):x})" if iacl.value_() else "NULL"
            mhdr = vp.ingress.offloads.modify_metadata
            if mhdr.value_():
                owner = str(mhdr.owner).split(")")[-1]
                mhdr_s = f"{mhdr.value_():#x}(owner={owner},id=0x{int(mhdr.id):x})"
            else:
                mhdr_s = "NULL"
            mrule = vp.ingress.offloads.modify_metadata_rule
            mrule_s = f"{mrule.value_():#x}" if mrule.value_() else "NULL"
            print(
                f"    vp 0x{vp_num:04x} ({tag:<7}): meta=0x{md:x} (def=0x{dmd:x}, reg_c_0=0x{rc0:08x}) "
                f"in_acl={iacl_s} mod_hdr={mhdr_s} mod_rule={mrule_s}"
            )

    # 6. Shared FDB, Peer Miss Rules, & Manager Vport Egress Bounce Rules
    print("\n[6] Shared FDB (single_fdb) & Manager-Vport Egress Bounce Rules (vport_lag)")
    master_m = next((m for m in members if m["is_master"]), None)
    master_root_id = None
    for m in members:
        mdev = m["mdev"]
        esw = mdev.priv.eswitch
        st = mdev.priv.steering
        if not esw.value_():
            continue
        st_mode = str(st.mode).split(")")[-1] if st.value_() else "?"
        rft = st.fdb_root_ns.root_ft if (st.value_() and st.fdb_root_ns.value_()) else None
        rft_s = f"{rft.value_():#x}(id=0x{int(rft.id):x})" if (rft is not None and rft.value_()) else "NULL"
        if m["is_master"] and rft is not None and rft.value_():
            master_root_id = int(rft.id)
        sfdb = esw.fdb_table.offloads.slow_fdb
        sfdb_s = f"{sfdb.value_():#x}(id=0x{int(sfdb.id):x})" if sfdb.value_() else "NULL"
        note = ""
        if (mode_flags & (1 << 1)) and not m["is_master"] and master_m is not None:
            note = (
                f"  [HW FDB root redirected -> {master_m['pci']} vhca={master_m['vhca_id']} "
                f"root_ft id=0x{master_root_id:x}]" if master_root_id is not None else ""
            )
        print(
            f"  {m['pci']} ({'MASTER' if m['is_master'] else 'SLAVE'}): steering={st_mode} "
            f"fdb_root_ft={rft_s} slow_fdb={sfdb_s}{note}"
        )

        # Peer miss rules
        pm_cnt = 0
        pm_hidden = 0
        for pvid, flows_v in xa_for_each(esw.fdb_table.offloads.peer_miss_rules.address_of_()):
            flows = cast("struct mlx5_flow_handle **", flows_v)
            peer_who = all_mdevs_vhca.get(int(pvid), "?")
            peer_m = next((x for x in members if x["vhca_id"] == int(pvid)), None)
            slots = int(peer_m["mdev"].priv.eswitch.total_vports) if peer_m else int(esw.total_vports)
            for si in range(slots):
                try:
                    fh = flows[si]
                except FaultError:
                    break
                if fh.value_():
                    pm_cnt += 1
                    if verbose or pm_cnt <= 8:
                        print(
                            f"    peer_miss[vhca={int(pvid)}({peer_who}) slot={si}]: "
                            f"{format_flow_rule(fh, all_mdevs_vhca, regc0_to_src)}"
                        )
                    else:
                        pm_hidden += 1
        if pm_hidden:
            print(f"    ... (+{pm_hidden} more peer_miss rules; pass -v to show all)")
        elif pm_cnt == 0 and verbose:
            print("    peer_miss_rules: (none)")

        # Manager vport egress ACL + bounce rules
        mgr_vp = get_esw_vport(esw, int(esw.manager_vport.value_()))
        if mgr_vp is not None:
            eacl = mgr_vp.egress.acl
            etype = str(mgr_vp.egress.type).split(")")[-1]
            if eacl.value_():
                bgrp = mgr_vp.egress.offloads.bounce_grp
                bgrp_s = f"{bgrp.value_():#x}(id=0x{int(bgrp.id):x})" if bgrp.value_() else "NULL"
                print(
                    f"    mgr_vp(0x{int(mgr_vp.vport):x}) egress.acl={eacl.value_():#x}(id=0x{int(eacl.id):x}) "
                    f"type={etype} bounce_grp={bgrp_s}"
                )
                for bk, bv in xa_for_each(mgr_vp.egress.offloads.bounce_rules.address_of_()):
                    fh = cast("struct mlx5_flow_handle *", bv)
                    print(
                        f"      bounce_rule[key=vhca {int(bk)}]: "
                        f"{format_flow_rule(fh, all_mdevs_vhca, regc0_to_src)}"
                    )
            else:
                extra = " (cleared by vport_lag_add_one; bounce lives on slave)" if (
                    m["is_master"] and etype == "VPORT_EGRESS_ACL_TYPE_SHARED_FDB"
                ) else ""
                print(f"    mgr_vp(0x{int(mgr_vp.vport):x}) egress.acl=NULL type={etype}{extra}")

    # 7. LAG Demux FT / FG / Rules
    print("\n[7] LAG Demux (fn->lag_demux_ft / lag_demux_fg / lag_demux_rules)")
    any_demux = False
    for m in members:
        fn = m["fn"]
        try:
            dft = fn.lag_demux_ft
            dfg = fn.lag_demux_fg
        except AttributeError:
            print("  (lag_demux_* fields not present in this tree)")
            any_demux = True
            break
        if not dft.value_() and not dfg.value_():
            continue
        any_demux = True
        managed = "SW-managed (FT+FG matching reg_c_0)" if dfg.value_() else "FW-managed (no FG)"
        dft_s = f"{dft.value_():#x}(id=0x{int(dft.id):x}, max_fte={int(dft.max_fte)})" if dft.value_() else "NULL"
        dfg_s = f"{dfg.value_():#x}(id=0x{int(dfg.id):x})" if dfg.value_() else "NULL"
        print(f"  {m['pci']} ({'MASTER' if m['is_master'] else 'SLAVE'}): {managed}")
        print(f"    demux_ft={dft_s}  demux_fg={dfg_s}")
        rcnt = 0
        for dk, dv in xa_for_each(fn.lag_demux_rules.address_of_()):
            fh = cast("struct mlx5_flow_handle *", dv)
            rcnt += 1
            print(
                f"    rule[vport_idx={int(dk)}, ib_port={int(dk) + 1}]: "
                f"{format_flow_rule(fh, all_mdevs_vhca, regc0_to_src)}"
            )
        if rcnt == 0:
            print("    (no demux rules)")
    if not any_demux:
        print("  (no LAG demux table allocated)")

    # 8. Representors & IB bond device
    print("\n[8] E-Switch Representors & RDMA Bond Device")
    for m in members:
        esw = m["mdev"].priv.eswitch
        if not esw.value_():
            continue
        all_reps = []
        shown_reps = []
        hidden_counts = {}
        for vnum, rp in xa_for_each(esw.offloads.vport_reps.address_of_()):
            rep = cast("struct mlx5_eswitch_rep *", rp)
            v = int(vnum) & 0xFFFF
            es_n = int(rep.rep_data[0].state.counter.value_())
            ibs_n = int(rep.rep_data[1].state.counter.value_())
            es = rep_state_names.get(es_n, "?")
            ibs = rep_state_names.get(ibs_n, "?")
            nd_s = ""
            ep = rep.rep_data[0].priv
            if ep.value_():
                try:
                    rpriv = cast("struct mlx5e_rep_priv *", ep)
                    if rpriv.netdev.value_():
                        nd_s = f"({rpriv.netdev.name.string_().decode()})"
                except Exception:
                    pass
            item = f"vp=0x{v:x}[ETH:{es}{nd_s},IB:{ibs}]"
            all_reps.append((es_n, ibs_n, item))
        for es_n, ibs_n, item in all_reps:
            if verbose or len(all_reps) <= 8 or es_n == 2 or ibs_n == 2:
                shown_reps.append(item)
            else:
                k = f"{rep_state_names.get(es_n, '?')}/{rep_state_names.get(ibs_n, '?')}"
                hidden_counts[k] = hidden_counts.get(k, 0) + 1
        if hidden_counts:
            summary = ", ".join(f"{cnt} {k}" for k, cnt in sorted(hidden_counts.items()))
            shown_reps.append(f"(+{summary} not loaded; -v for all)")
        print(f"  {m['pci']} reps: {', '.join(shown_reps) if shown_reps else '(none)'}")

    ibdevs = find_bond_ibdevs(members)
    if ibdevs:
        for addr, ibd in ibdevs.items():
            if isinstance(ibd, int):
                print(f"  mlx5_ib_dev {addr:#x} (mlx5_ib debuginfo unavailable)")
                continue
            ib_name = ibd.ib_dev.name.string_().decode()
            owner_pci = dev_name(ibd.mdev)
            print(
                f"  IB dev {ib_name} ({addr:#x}): owner={owner_pci} "
                f"lag_active={int(ibd.lag_active.value_())} lag_ports={int(ibd.lag_ports.value_())} "
                f"num_ports={int(ibd.num_ports.value_())} is_rep={int(ibd.is_rep.value_())}"
            )
            for i in range(int(ibd.num_ports)):
                rep = ibd.port[i].rep
                if not rep.value_():
                    continue
                rvp = int(rep.vport.value_())
                resw = dev_name(rep.esw.dev)
                nd_s = "-"
                ep = rep.rep_data[0].priv
                if ep.value_():
                    try:
                        rpriv = cast("struct mlx5e_rep_priv *", ep)
                        if rpriv.netdev.value_():
                            nd_s = rpriv.netdev.name.string_().decode()
                    except Exception:
                        pass
                print(
                    f"    port {i + 1} (vport_idx={i}): {resw} vp=0x{rvp:x} "
                    f"({vport_label(rvp)}) netdev={nd_s}"
                )
    else:
        print("  (no IB representor/bond device attached)")

    # 9. Optional v2p_map / tracker / port_sel (shown for non-MPESW active LAGs or -v)
    show_tx = verbose or (mode_val != 0 and mode_val != const_val("MLX5_LAG_MODE_MPESW", 4))
    if show_tx:
        print("\n[9] TX Affinity (v2p_map) / Tracker / port_sel")
        v2p = ldev.v2p_map
        if v2p.value_() and ports > 0 and buckets > 0:
            for i in range(ports):
                row = [int(v2p[i * buckets + j]) for j in range(buckets)]
                print(f"  v2p_map[member {i}] -> {row}")
        else:
            print(f"  v2p_map: unused (ports={ports}, buckets={buckets})")
        tr = ldev.tracker
        print(
            f"  tracker: is_bonded={int(tr.is_bonded.value_())} tx_type={tr.tx_type} "
            f"hash_type={tr.hash_type} has_inactive={int(tr.has_inactive.value_())} "
            f"bond_speed={int(tr.bond_speed_mbps.value_())}Mbps"
        )
        ps = ldev.port_sel
        num_tt = const_val("MLX5_NUM_TT", 0)
        defs = []
        for i in range(num_tt):
            d = ps.outer.definers[i]
            if d.value_():
                defs.append(f"outer[{i}]=ft(id=0x{int(d.ft.id.value_()):x})")
        print(f"  port_sel: tunnel={int(ps.tunnel.value_())} definers={', '.join(defs) if defs else '(none)'}")

    # 10. Concise live dataflow summary for active shared-FDB virt-LAG MPESW
    if mode_val == const_val("MLX5_LAG_MODE_MPESW", 4) and (mode_flags & (1 << 1)) and master_m:
        print("\n[Summary: Live Packet & Control-Plane Wiring]")
        m_esw = master_m["mdev"].priv.eswitch
        m_mgr = int(m_esw.manager_vport.value_()) if m_esw.value_() else 0
        m_dft = master_m["fn"].lag_demux_ft
        m_dft_id = f"0x{int(m_dft.id):x}" if m_dft.value_() else "?"
        for s in members:
            if s["is_master"]:
                continue
            s_md = int(pf_md_ptr[s["xa_idx"]].value_()) if pf_md_ptr.value_() else 0
            s_rc0 = (s_md << 16) & 0xFFFFFFFF
            s_esw = s["mdev"].priv.eswitch
            s_mgr = int(s_esw.manager_vport.value_()) if s_esw.value_() else 0
            print(
                f"  RX ({s['pci']} uplink {s['uplink_netdev']}): ingress ACL stamps reg_c_0=0x{s_rc0:08x}\n"
                f"    -> slave HW FDB root redirected to master {master_m['pci']} (vhca={master_m['vhca_id']}, root_ft id=0x{master_root_id or 0:x})\n"
                f"    -> master LAG demux FT (id={m_dft_id}) matches reg_c_0=0x{s_rc0:08x} -> VHCA_RX vhca={s['vhca_id']} ({s['pci']})"
            )
            print(
                f"  Egress ({s['pci']} mgr vp=0x{s_mgr:x}): slave egress ACL bounce -> "
                f"master {master_m['pci']} mgr vp=0x{m_mgr:x} (vhca={master_m['vhca_id']})"
            )
    print("")


def main():
    global P, LITTLE
    ap = argparse.ArgumentParser(
        description="Dump mlx5 LAG internals (virt-LAG / MPESW / shared-FDB / phys-LAG)"
    )
    ap.add_argument(
        "target",
        nargs="?",
        help="filter by PCI BDF (e.g. 0000:08:00.2), netdev (e.g. enp8s0f0v0), or ldev hex addr",
    )
    ap.add_argument("--active", action="store_true", help="only dump active LAGs (mode != NONE)")
    ap.add_argument("--virt", action="store_true", help="only dump virt_lag groups")
    ap.add_argument("-v", "--verbose", action="store_true", help="include extra v2p_map/tracker/port_sel details")
    ap.add_argument("--force-symbols", action="store_true", help="force-load vmlinux/mlx5 symbols ignoring build-ID")
    args = ap.parse_args()

    P = init_program(force_symbols=args.force_symbols)
    LITTLE = bool(P.platform.flags & drgn.PlatformFlags.IS_LITTLE_ENDIAN)

    mdevs = collect_devices()
    all_vhca = {}
    ldevs = {}
    no_lag = []
    for mdev in mdevs:
        all_vhca[dev_vhca_id(mdev)] = dev_name(mdev)
        ldev = mdev.priv.lag
        if ldev.value_():
            ldevs.setdefault(ldev.value_(), []).append(mdev)
        else:
            no_lag.append(mdev)

    if no_lag and not args.target:
        names = ", ".join(dev_name(d) for d in no_lag)
        print(f"mlx5 devices with priv.lag == NULL: {names}\n")

    if not ldevs:
        print("No struct mlx5_lag instances found.")
        return

    matched = 0
    for addr, grp_mdevs in ldevs.items():
        ldev = Object(P, "struct mlx5_lag", address=addr).address_of_()
        if args.active and int(ldev.mode.value_()) == 0:
            continue
        if args.virt:
            try:
                if not bool(ldev.virt_lag.value_()):
                    continue
            except AttributeError:
                continue
        if args.target:
            t = args.target.lower()
            hit = t in (f"{addr:#x}", f"{addr:x}")
            if not hit:
                for d in grp_mdevs:
                    if t == dev_name(d).lower() or t == get_uplink_netdev_name(d).lower():
                        hit = True
                        break
            if not hit:
                continue
        matched += 1
        dump_lag(ldev, all_vhca, verbose=args.verbose)

    if matched == 0:
        print(f"No LAG matched filter (target={args.target}, active={args.active}, virt={args.virt}).")


main()
