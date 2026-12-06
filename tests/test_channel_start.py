"""Compile the actual channel start and transmit entry with recorded USB commands."""
from pathlib import Path
import subprocess
import tempfile
source = (Path(__file__).resolve().parents[1] / 'kernel/cancasexl.c').read_text()
start = source[source.index('static int start_hw('):source.index('static int stop_hw(')]
xmit = source[source.index('static netdev_tx_t xl_xmit('):source.index('/* This device supports Classical CAN only')]
start_prefix = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#include <linux/can/netlink.h>
typedef uint8_t u8; typedef uint16_t u16; typedef uint32_t u32;
struct xl { u8 cmd[512]; };
struct xl_chan { struct xl *xl; unsigned index;
 struct { struct can_bittiming bittiming; u32 ctrlmode; } can; };
static void put_unaligned_le32(u32 v, u8 *p) { for (int i = 0; i < 4; i++) p[i] = (u8)(v >> (8 * i)); }
static u32 le32(const u8 *p) { return p[0] | p[1] << 8 | p[2] << 16 | (u32)p[3] << 24; }
static u8 sent[8][24];
static unsigned lengths[8], count;
static int fail_at = -1;
static void setup_cmd(struct xl *x, u16 op, u16 ch) { memset(x->cmd, 0, 512); x->cmd[0] = (u8)op; x->cmd[2] = (u8)ch; }
static int command(struct xl *x, unsigned len, unsigned expected)
{
 (void)expected;
 if ((int)count == fail_at) return -5;
 memcpy(sent[count], x->cmd, 24); lengths[count++] = len;
 return 0;
}
static int simple(struct xl *x, u16 op, u16 ch, unsigned len) { setup_cmd(x, op, ch); return command(x, len, 6); }
static int filter(struct xl *x, unsigned ch, bool on) { setup_cmd(x, 0x22, (u16)ch); x->cmd[4] = on; return command(x, 267, 6); }
'''
start_checks = r'''
int main(void) {
 struct xl x; struct xl_chan c = {.xl = &x, .index = 1};
 /* 500 kbit/s as the CAN core calculates it for 8 MHz: 16 quanta, 87.5 % */
 c.can.bittiming = (struct can_bittiming){.bitrate = 500000, .prop_seg = 6, .phase_seg1 = 7,
                                          .phase_seg2 = 2, .sjw = 1, .brp = 1};
 assert(start_hw(&c) == 0 && count == 5);
 assert(sent[0][0] == 0x23 && lengths[0] == 12 && sent[1][0] == 0x22 && sent[1][4] == 1);
 assert(sent[2][0] == 0x1d && sent[2][2] == 1 && lengths[2] == 24);
 assert(le32(sent[2] + 4) == 500000 && le32(sent[2] + 8) == 13 && le32(sent[2] + 12) == 2);
 assert(le32(sent[2] + 16) == 1 && le32(sent[2] + 20) == 1);
 assert(sent[3][0] == 0x1c && sent[3][2] == 1 && lengths[3] == 8 && le32(sent[3] + 4) == 1);
 assert(sent[4][0] == 0x18 && lengths[4] == 4);
 /* The former fixed 500 kbit/s profile remains selectable: TSEG1 4, TSEG2 3, SJW 1. */
 count = 0;
 c.can.bittiming = (struct can_bittiming){.bitrate = 500000, .prop_seg = 1, .phase_seg1 = 3,
                                          .phase_seg2 = 3, .sjw = 1, .brp = 2};
 assert(start_hw(&c) == 0);
 assert(le32(sent[2] + 4) == 500000 && le32(sent[2] + 8) == 4 && le32(sent[2] + 12) == 3 && le32(sent[2] + 16) == 1);
 /* Listen-only selects output mode 2; other control modes do not. */
 count = 0; c.can.ctrlmode = CAN_CTRLMODE_LISTENONLY | CAN_CTRLMODE_CC_LEN8_DLC;
 c.can.bittiming = (struct can_bittiming){.bitrate = 83333, .prop_seg = 7, .phase_seg1 = 6,
                                          .phase_seg2 = 2, .sjw = 2, .brp = 6};
 assert(start_hw(&c) == 0 && count == 5);
 assert(le32(sent[2] + 4) == 83333 && le32(sent[2] + 8) == 13 && le32(sent[2] + 12) == 2 && le32(sent[2] + 16) == 2);
 assert(sent[3][0] == 0x1c && le32(sent[3] + 4) == 2);
 count = 0; c.can.ctrlmode = CAN_CTRLMODE_CC_LEN8_DLC;
 assert(start_hw(&c) == 0 && le32(sent[3] + 4) == 1);
 /* Every command failure ends the sequence and is passed on. */
 for (int i = 0; i < 5; i++) { count = 0; fail_at = i; assert(start_hw(&c) == -5 && (int)count == i); }
 return 0;
}
'''
xmit_prefix = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <linux/can/netlink.h>
typedef uint32_t u32;
typedef int netdev_tx_t;
enum { NETDEV_TX_OK = 0, NETDEV_TX_BUSY = 16 };
struct sk_buff { int freed; };
struct xl { bool dead, fault; };
struct xl_chan;
struct net_device { struct xl_chan *priv; struct { unsigned tx_dropped; } stats; int stopped; };
struct xl_chan { struct xl *xl; int txlock; struct sk_buff *queued; struct { u32 ctrlmode; } can; };
#define netdev_priv(n) ((n)->priv)
#define READ_ONCE(x) (x)
#define spin_lock(x) ((void)(x))
#define spin_unlock(x) ((void)(x))
static bool invalid;
static bool can_dropped_invalid_skb(struct net_device *n, struct sk_buff *s) { (void)n; if (invalid) s->freed++; return invalid; }
static void dev_kfree_skb_any(struct sk_buff *s) { s->freed++; }
static void netif_stop_queue(struct net_device *n) { n->stopped++; }
'''
xmit_checks = r'''
int main(void) {
 struct xl x = {0}; struct xl_chan c = {.xl = &x}; struct net_device n = {.priv = &c};
 struct sk_buff a = {0}, b = {0}, d = {0}, e = {0};
 /* A listening channel drops the frame: nothing is queued, the queue keeps running. */
 c.can.ctrlmode = CAN_CTRLMODE_LISTENONLY;
 assert(xl_xmit(&a, &n) == NETDEV_TX_OK && a.freed == 1 && !c.queued);
 assert(n.stats.tx_dropped == 1 && !n.stopped);
 c.can.ctrlmode = 0;
 assert(xl_xmit(&b, &n) == NETDEV_TX_OK && !b.freed && c.queued == &b);
 assert(n.stats.tx_dropped == 1 && n.stopped == 1);
 assert(xl_xmit(&d, &n) == NETDEV_TX_BUSY && !d.freed && c.queued == &b);
 invalid = true;
 assert(xl_xmit(&e, &n) == NETDEV_TX_OK && e.freed == 1 && c.queued == &b);
 return 0;
}
'''
with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp)
    for name, text in (('start', start_prefix + start + start_checks), ('xmit', xmit_prefix + xmit + xmit_checks)):
        (path / f'{name}.c').write_text(text)
        subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', str(path / f'{name}.c'), '-o', str(path / name)], check=True)
        subprocess.run([str(path / name)], check=True)
print('PASS: bit timing and output mode commands, listen-only transmit drop, command failure propagation')
