#!/bin/bash
# Reproduce "unregister_netdevice: waiting for <dev> to become free" caused by
# an offloaded xfrm policy kept alive by live TCP sockets (PF, legacy eswitch).
#
# Topology (two hosts, back-to-back cabled CX7 ports):
#   DUT host  enp8s0f0 (192.168.1.64)  <----cable---->  PEER host enp8s0f0 (192.168.1.63)
# This script runs on the DUT host and drives the peer over ssh (root, key auth).
#
# Usage: PEER_HOST=<peer mgmt ip/hostname> ./xfrm_pf_policy_leak_repro.sh [dut_netdev] [peer_netdev]
#   defaults: dut_netdev=enp8s0f0 peer_netdev=enp8s0f0
#
# WARNING: the DUT PF is unbound from mlx5_core at the end (that is the
# trigger). Do NOT use the NIC port you are logged in through (enp8s0f1 is
# left untouched).
#
# Env knobs: PEER_HOST (required), DUT_IP, PEER_IP, TRAFFIC_SECS (default 600),
#            WAIT_SECS (default 150), SKIP_UNBIND=1 to stop before the trigger.
set -u

DUT=${1:-enp8s0f0}
PEER=${2:-enp8s0f0}
PEER_HOST=${PEER_HOST:?set PEER_HOST to the peer machine mgmt ip/hostname}
DUT_IP=${DUT_IP:-192.168.1.64}
PEER_IP=${PEER_IP:-192.168.1.63}
KEY=0x6aec51b26a82e2a417bc2612507aba4e4204d4b6
TRAFFIC_SECS=${TRAFFIC_SECS:-600}
WAIT_SECS=${WAIT_SECS:-150}
SPI_P2D=0x154a      # peer -> dut
SPI_D2P=0x154b      # dut  -> peer

log() { echo "[$(date +%T)] $*"; }
die() { log "ERROR: $*"; exit 1; }

peer() { ssh -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=no \
	-o UserKnownHostsFile=/dev/null -o LogLevel=ERROR root@$PEER_HOST "$@"; }

[ "$(id -u)" = 0 ] || die "run as root"
for c in ip iperf3 devlink ethtool ssh; do command -v $c >/dev/null || die "missing $c"; done
[ -d /sys/class/net/$DUT ] || die "no such netdev $DUT"
peer "[ -d /sys/class/net/$PEER ] && command -v iperf3 >/dev/null" \
	|| die "cannot ssh to $PEER_HOST, or no netdev $PEER / iperf3 there"

DUT_PCI=$(basename "$(readlink -f /sys/class/net/$DUT/device)")
PEER_PCI=$(peer "basename \$(readlink -f /sys/class/net/$PEER/device)")
log "DUT=$DUT ($DUT_PCI)  PEER=$PEER_HOST:$PEER ($PEER_PCI)"

cleanup() {
	log "cleanup"
	pkill -9 iperf3 2>/dev/null
	peer "pkill -9 iperf3; ip xfrm state flush; ip xfrm policy flush" 2>/dev/null
	ip xfrm state flush 2>/dev/null
	ip xfrm policy flush 2>/dev/null
	# rebind DUT if it was unbound
	[ -e /sys/bus/pci/devices/$DUT_PCI/driver ] || \
		echo $DUT_PCI > /sys/bus/pci/drivers/mlx5_core/bind 2>/dev/null
}
trap cleanup EXIT

# ---- setup ---------------------------------------------------------------
devlink dev eswitch set pci/$DUT_PCI mode legacy 2>/dev/null
peer "devlink dev eswitch set pci/$PEER_PCI mode legacy" 2>/dev/null

ip addr flush dev $DUT
ip addr add $DUT_IP/24 dev $DUT && ip link set $DUT up
peer "ip addr flush dev $PEER; ip addr add $PEER_IP/24 dev $PEER && ip link set $PEER up" \
	|| die "peer addr setup"

ethtool -K $DUT esp-hw-offload on || log "WARN: esp-hw-offload on $DUT failed"
peer "ethtool -K $PEER esp-hw-offload on" || log "WARN: esp-hw-offload on $PEER failed"

# ping to make sure the link/ARP works before IPsec
ping -c 2 -W 2 $PEER_IP >/dev/null || die "no L2/L3 connectivity between ports"

ip xfrm state flush; ip xfrm policy flush
peer "ip xfrm state flush; ip xfrm policy flush"

AEAD="aead rfc4106(gcm(aes)) $KEY 128"
PAEAD="aead 'rfc4106(gcm(aes))' $KEY 128"   # quoted for the remote shell

# DUT side: in  = peer->dut, out = dut->peer
ip xfrm state add src $PEER_IP dst $DUT_IP proto esp spi $SPI_P2D reqid $SPI_P2D mode transport \
	$AEAD offload packet dev $DUT dir in  || die "dut state in"
ip xfrm state add src $DUT_IP dst $PEER_IP proto esp spi $SPI_D2P reqid $SPI_D2P mode transport \
	$AEAD offload packet dev $DUT dir out || die "dut state out"
ip xfrm policy add src $PEER_IP/32 dst $DUT_IP/32 offload packet dev $DUT dir in \
	tmpl src $PEER_IP dst $DUT_IP proto esp reqid $SPI_P2D mode transport || die "dut policy in"
ip xfrm policy add src $DUT_IP/32 dst $PEER_IP/32 offload packet dev $DUT dir out \
	tmpl src $DUT_IP dst $PEER_IP proto esp reqid $SPI_D2P mode transport || die "dut policy out"

# Peer side (mirror)
peer "ip xfrm state add src $PEER_IP dst $DUT_IP proto esp spi $SPI_P2D reqid $SPI_P2D mode transport \
	$PAEAD offload packet dev $PEER dir out" || die "peer state out"
peer "ip xfrm state add src $DUT_IP dst $PEER_IP proto esp spi $SPI_D2P reqid $SPI_D2P mode transport \
	$PAEAD offload packet dev $PEER dir in" || die "peer state in"
peer "ip xfrm policy add src $PEER_IP/32 dst $DUT_IP/32 offload packet dev $PEER dir out \
	tmpl src $PEER_IP dst $DUT_IP proto esp reqid $SPI_P2D mode transport" || die "peer policy out"
peer "ip xfrm policy add src $DUT_IP/32 dst $PEER_IP/32 offload packet dev $PEER dir in \
	tmpl src $DUT_IP dst $PEER_IP proto esp reqid $SPI_D2P mode transport" || die "peer policy in"

log "xfrm state (DUT):";  ip xfrm state  | grep -E "^src|mode packet|offload" | head
log "xfrm policy (DUT):"; ip xfrm policy | grep -E "^src|offload" | head

# ---- traffic: same as the ticket (client on DUT, one normal + one -R) ------
peer "iperf3 -s -p 5201 -D; iperf3 -s -p 5202 -D"
sleep 1
iperf3 -c $PEER_IP -p 5201      -t $TRAFFIC_SECS -i 0 >/tmp/iperf_a.log 2>&1 &
iperf3 -c $PEER_IP -p 5202 -R   -t $TRAFFIC_SECS -i 0 >/tmp/iperf_b.log 2>&1 &
sleep 5

t0=$(cat /sys/class/net/$DUT/statistics/tx_bytes); sleep 2
t1=$(cat /sys/class/net/$DUT/statistics/tx_bytes)
log "DUT tx bytes in 2s: $((t1 - t0))"
[ $((t1 - t0)) -gt 1000000 ] || die "traffic is not flowing, repro invalid"
log "ipsec counters:"; ethtool -S $DUT | grep -i ipsec | head

[ "${SKIP_UNBIND:-0}" = 1 ] && { log "SKIP_UNBIND=1, stopping before trigger"; exit 0; }

# ---- trigger: unregister the DUT netdev while iperf3 is still running -----
log "unbinding $DUT_PCI from mlx5_core (trigger) ..."
dmesg -C
start=$(date +%s)
( echo $DUT_PCI > /sys/bus/pci/drivers/mlx5_core/unbind ) &
UNB=$!

hung=0
while kill -0 $UNB 2>/dev/null; do
	if [ $(( $(date +%s) - start )) -ge $WAIT_SECS ]; then break; fi
	if [ $hung = 0 ] && dmesg | grep -q "unregister_netdevice: waiting for"; then
		hung=1
		log "REPRODUCED: kernel is waiting for $DUT to become free"
		dmesg | grep -a -A16 "ref_tracker" | head -40
		log "iperf3 still running: $(pgrep -c iperf3)"
	fi
	sleep 1
done

if kill -0 $UNB 2>/dev/null; then
	log "unbind still blocked after $WAIT_SECS s; killing iperf3 to release it"
	pkill -9 iperf3
	wait $UNB
	log "unbind finished $(( $(date +%s) - start )) s after start (after iperf kill)"
	RESULT="HANG (needs sockets closed)"
else
	wait $UNB
	el=$(( $(date +%s) - start ))
	log "unbind finished in ${el}s with iperf3 still running: $(pgrep -c iperf3)"
	[ $hung = 1 ] && RESULT="SLOW (waited, then released)" || RESULT="OK (no hang)"
fi
log "RESULT: $RESULT"
dmesg | grep -a -E "unregister_netdevice|ref_tracker|WARN|BUG" | head
