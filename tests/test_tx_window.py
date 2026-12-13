"""Compile the actual transmit path against a simulated USB core and CAN echo ring.

Covered: xl_xmit with its completion, the receipt branch of record(), the
transmit ring helpers, the channel stop with the queue flush, cancel_tx(),
and bus-off and a halted channel with open frames. A receipt that does not
fit marks the channel; the restart itself is in tests/test_recovery.py.
Frames with a raw DLC of 9..15 (len8_dlc) go through xl_xmit and their
receipts through record(), with and without cc-len8-dlc.
"""
from pathlib import Path
import re
import subprocess
import tempfile

source = (Path(__file__).resolve().parents[1] / 'kernel/cancasexl.c').read_text()
defines = ''.join(re.findall(r'^#define XL_TX_(?:WINDOW|TAG) .*\n', source, re.M))
assert defines.count('#define') == 2
ring = source[source.index('/* Frames handed to the device whose receipt'):source.index('/* Opcode 0x1d: bit rate')]
stop = source[source.index('static int stop_hw('):source.index('static void fault_device(')]
halt = source[source.index('static int halt_channel('):source.index('/* Called by worker with io held, independently')]
busoff = source[source.index('static int enter_bus_off('):source.index('static int controller_status(')]
receipt =source[source.index('static int record('):source.index('/* Validate entire transfer')]
xmit = source[source.index('/* Completion of a transmit URB.'):source.index('/* This device supports Classical CAN only')]
# The fault injection of development builds is compiled out, as in the installed module.
marker = '#else /* no fault injection */'
hooks = source[source.index(marker) + len(marker):source.index('#endif /* XL_TEST */')]
prefix = r'''
#include <assert.h>
#include <errno.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <linux/can.h>
#include <linux/can/error.h>
#include <linux/can/netlink.h>
typedef uint8_t u8; typedef uint16_t u16; typedef uint32_t u32;
typedef int netdev_tx_t;
enum { NETDEV_TX_OK = 0, NETDEV_TX_BUSY = 16 };
#ifndef CAN_MAX_RAW_DLC
#define CAN_MAX_RAW_DLC 15
#endif
#define HZ 100
#define GFP_ATOMIC 0
#define URB_FREE_BUFFER 0x100
#define can_cc_dlc2len(d) ((d) > 8 ? 8 : (d))
#define READ_ONCE(v) (v)
#define WRITE_ONCE(v, value) ((v) = (value))
/* As in include/linux/can/length.h. */
static u8 can_get_cc_dlc(const struct can_frame *f, u32 mode)
{
 return (mode & CAN_CTRLMODE_CC_LEN8_DLC) && f->len == 8 && f->len8_dlc > 8 &&
        f->len8_dlc <= CAN_MAX_RAW_DLC ? f->len8_dlc : f->len;
}
static void can_frame_set_cc_len(struct can_frame *f, u8 dlc, u32 mode)
{
 if ((mode & CAN_CTRLMODE_CC_LEN8_DLC) && dlc > 8) f->len8_dlc = dlc;
 f->len = can_cc_dlc2len(dlc);
}
static u16 get_unaligned_le16(const u8 *p) { return (u16)(p[0] | p[1] << 8); }
static u32 get_unaligned_le32(const u8 *p) { return p[0] | p[1] << 8 | p[2] << 16 | (u32)p[3] << 24; }
static void put_unaligned_le16(u16 v, u8 *p) { p[0] = (u8)v; p[1] = (u8)(v >> 8); }
static void put_unaligned_le32(u32 v, u8 *p) { for (int i = 0; i < 4; i++) p[i] = (u8)(v >> (8 * i)); }

/* Order of the USB operations of a channel stop: K = URBs taken back,
 * Cxx = command, Fn = flush record on endpoint n. */
static char trail[128];
static void say(const char *fmt, ...)
{
 va_list ap;
 size_t n = strlen(trail);
 va_start(ap, fmt);
 trail[n++] = ' ';
 vsnprintf(trail + n, sizeof(trail) - n, fmt, ap);
 va_end(ap);
}

struct sk_buff { unsigned char *data; struct can_frame frame; int freed, echoed; struct { long hwtstamp; } stamp; };
struct usb_device { int dev; };
struct usb_anchor;
struct urb { int status, length, pipe, refs; void *context, *transfer_buffer; unsigned transfer_flags;
 void (*complete)(struct urb *); struct usb_anchor *anchor; };
struct usb_anchor { struct urb *urbs[64]; unsigned n; };
struct xl;
struct net_device { void *priv; bool stopped;
 struct { unsigned rx_over_errors, tx_bytes, tx_packets, tx_dropped, rx_dropped, rx_packets, rx_bytes; } stats; };
struct xl_chan {
 struct { struct sk_buff *echo_skb[XL_TX_WINDOW]; u32 ctrlmode; enum can_state state; } can;
 struct xl *xl; struct net_device *net; unsigned index; int txlock, berr_lock;
 struct can_frame sent[XL_TX_WINDOW];
 unsigned tx_head, tx_tail; bool tx_open; unsigned long deadline;
 struct usb_anchor tx_urbs; int tx_status;
 bool active, closing, pending_can_error, bec_valid, diagnostic_armed, tx_resync;
 unsigned tx_restarts;
};
struct xl { struct usb_device *usb; struct net_device *net[2]; bool dead, fault; u8 cmd[512], tx[24]; };
#define rx_overrun(c) ((void)(c)->net->stats.rx_over_errors++)
#define netdev_priv(n) ((struct xl_chan *)(n)->priv)
static unsigned long jiffies;
static int errors, warnings;
#define dev_err(dev, ...) ((void)(dev), errors++)
static char warning[160];
#define dev_warn(dev, ...) ((void)(dev), warnings++, snprintf(warning, sizeof(warning), __VA_ARGS__))
#define diagnostic_record(c, r) ((void)(c), (void)(r))
#define can_error(c, r) (0)
#define controller_status(c, r) (0)
#define skb_hwtstamps(s) (&(s)->stamp)
#define ns_to_ktime(t) (t)
#define xl_timestamp_ns(r) ((long)(r)[4])
static int delivered;
static void netif_rx(struct sk_buff *s) { (void)s; delivered++; }

/* Spinlocks: never nested, never held while the USB core may sleep. */
static int lockdepth;
#define spin_lock(l) ((void)(l), assert(lockdepth == 0), lockdepth++)
#define spin_unlock(l) ((void)(l), assert(lockdepth == 1), lockdepth--)
#define spin_lock_bh(l) spin_lock(l)
#define spin_unlock_bh(l) spin_unlock(l)
#define spin_lock_irqsave(l, f) ((f) = 0, spin_lock(l))
#define spin_unlock_irqrestore(l, f) ((void)(f), spin_unlock(l))

static int stops, wakes, carriers_off;
static void netif_stop_queue(struct net_device *n) { n->stopped = true; stops++; }
static void netif_wake_queue(struct net_device *n) { n->stopped = false; wakes++; }
static void netif_tx_disable(struct net_device *n) { assert(lockdepth == 0); n->stopped = true; }
static void netif_carrier_off(struct net_device *n) { (void)n; carriers_off++; }

/* CAN core at bus-off: error frame, state change, restart handling. */
static bool err_skb_fail;
static struct sk_buff err_skbs[4];
static unsigned nerr;
static int state_changes, bus_offs;
static struct sk_buff *alloc_can_err_skb(struct net_device *n, struct can_frame **cf)
{
 (void)n;
 if (err_skb_fail) return NULL;
 assert(nerr < 4);
 *cf = &err_skbs[nerr].frame;
 return &err_skbs[nerr++];
}
static void can_change_state(struct net_device *n, struct can_frame *cf, enum can_state tx, enum can_state rx)
{
 struct xl_chan *c = n->priv;
 assert(tx == CAN_STATE_BUS_OFF && rx == CAN_STATE_ERROR_ACTIVE && !cf == err_skb_fail);
 /* The channel is stopped and owns no frame when the state is published. */
 assert(!c->active && c->tx_head == c->tx_tail && !c->tx_open);
 c->can.state = tx; state_changes++;
}
static void can_bus_off(struct net_device *n)
{
 struct xl_chan *c = n->priv;
 assert(c->can.state == CAN_STATE_BUS_OFF && lockdepth == 0);
 bus_offs++;
}
static bool invalid;
static bool can_dropped_invalid_skb(struct net_device *n, struct sk_buff *s) { (void)n; if (invalid) s->freed++; return invalid; }
static void dev_kfree_skb_any(struct sk_buff *s) { s->freed++; }
static struct sk_buff *alloc_can_skb(struct net_device *n, struct can_frame **f) { (void)n; (void)f; assert(!"no receive frame in this test"); return NULL; }

/* CAN echo ring of the CAN core. */
static bool echo_fail;
static int can_put_echo_skb(struct sk_buff *s, struct net_device *n, unsigned idx, unsigned len)
{
 struct xl_chan *c = n->priv;
 (void)len;
 assert(lockdepth == 1 && idx < XL_TX_WINDOW);
 if (echo_fail || c->can.echo_skb[idx]) { s->freed++; return -EBUSY; }
 c->can.echo_skb[idx] = s;
 return 0;
}
static unsigned can_get_echo_skb(struct net_device *n, unsigned idx, void *p)
{
 struct xl_chan *c = n->priv;
 struct sk_buff *s = c->can.echo_skb[idx];
 (void)p;
 assert(s && lockdepth == 1);
 c->can.echo_skb[idx] = NULL;
 s->echoed++;
 return (s->frame.can_id & CAN_RTR_FLAG) ? 0 : s->frame.len;
}
static void can_free_echo_skb(struct net_device *n, unsigned idx, void *p)
{
 struct xl_chan *c = n->priv;
 (void)p;
 assert(c->can.echo_skb[idx]);
 c->can.echo_skb[idx]->freed++;
 c->can.echo_skb[idx] = NULL;
}

/* USB core: transmit URBs stay in flight until the test completes them. */
static bool urb_fail, buffer_fail;
static int submit_result, live_urbs, live_buffers, kills;
static u8 wire[512][24];
static int wire_ep[512];
static unsigned nwire, ninflight;
static struct urb *inflight[64];
static struct urb *usb_alloc_urb(int iso, int flags)
{
 struct urb *u;
 (void)iso; (void)flags;
 if (urb_fail) return NULL;
 u = calloc(1, sizeof(*u));
 u->refs = 1; live_urbs++;
 return u;
}
static void *kzalloc(size_t n, int flags) { (void)flags; if (buffer_fail) return NULL; live_buffers++; return calloc(1, n); }
static void usb_free_urb(struct urb *u)
{
 if (!u || --u->refs) return;
 if (u->transfer_flags & URB_FREE_BUFFER) { free(u->transfer_buffer); live_buffers--; }
 free(u); live_urbs--;
}
#define usb_sndbulkpipe(usb, ep) ((void)(usb), (ep))
static void usb_fill_bulk_urb(struct urb *u, struct usb_device *d, int pipe, void *buf, int len,
                              void (*fn)(struct urb *), void *context)
{
 (void)d;
 u->pipe = pipe; u->transfer_buffer = buf; u->length = len; u->complete = fn; u->context = context;
}
static void usb_anchor_urb(struct urb *u, struct usb_anchor *a) { assert(a->n < 64); a->urbs[a->n++] = u; u->anchor = a; u->refs++; }
static void usb_unanchor_urb(struct urb *u)
{
 struct usb_anchor *a = u->anchor;
 assert(a);
 for (unsigned i = 0; i < a->n; i++)
  if (a->urbs[i] == u) { a->urbs[i] = a->urbs[--a->n]; break; }
 u->anchor = NULL;
 usb_free_urb(u);
}
static int usb_submit_urb(struct urb *u, int flags)
{
 (void)flags;
 assert(u->anchor && (u->transfer_flags & URB_FREE_BUFFER)); /* anchored before it leaves */
 if (submit_result) return submit_result;
 assert(u->length == 24 && nwire < 512 && ninflight < 64);
 memcpy(wire[nwire], u->transfer_buffer, 24); wire_ep[nwire++] = u->pipe;
 u->refs++; inflight[ninflight++] = u;
 return 0;
}
/* The USB core unanchors the URB, calls its completion and drops its reference. */
static void finish(struct urb *u, int status)
{
 unsigned i;
 for (i = 0; i < ninflight && inflight[i] != u; i++) ;
 assert(i < ninflight);
 memmove(inflight + i, inflight + i + 1, (ninflight - i - 1) * sizeof(*inflight)); ninflight--;
 u->status = status;
 if (u->anchor) usb_unanchor_urb(u);
 u->complete(u);
 usb_free_urb(u);
}
static void complete_oldest(int status) { assert(ninflight); finish(inflight[0], status); }
static void usb_kill_anchored_urbs(struct usb_anchor *a)
{
 assert(lockdepth == 0); /* sleeps until the completions have run */
 say("K");
 while (a->n) { finish(a->urbs[0], -ENOENT); kills++; }
}
static int bulk_result, bulk_actual = 24;
static u8 flushed[24];
static int usb_bulk_msg(struct usb_device *d, int pipe, void *buf, int len, int *actual, int timeout)
{
 (void)d; (void)timeout;
 assert(lockdepth == 0 && len == 24);
 memcpy(flushed, buf, 24);
 say("F%d", pipe);
 *actual = bulk_result ? 0 : bulk_actual;
 return bulk_result;
}
/* Commands of the channel stop. */
static int fail_op;
static void setup_cmd(struct xl *x, u16 op, u16 ch) { memset(x->cmd, 0, 512); x->cmd[0] = (u8)op; x->cmd[2] = (u8)ch; }
static int command(struct xl *x, unsigned len, unsigned expected)
{
 (void)expected;
 say("C%02x", x->cmd[0]);
 if (x->cmd[0] == 0x20) assert(len == 8 && get_unaligned_le32(x->cmd + 4) == 9);
 return x->cmd[0] == fail_op ? -EIO : 0;
}
static int simple(struct xl *x, u16 op, u16 ch, unsigned len) { setup_cmd(x, op, ch); return command(x, len, 6); }
static int filter(struct xl *x, unsigned ch, bool on) { assert(!on); setup_cmd(x, 0x22, (u16)ch); return command(x, 267, 6); }
'''
checks = r'''
static struct xl x;
static struct sk_buff pool[700], *by_wire[512];
static unsigned used;
static struct sk_buff *frame(canid_t id, unsigned len, u8 fill)
{
 struct sk_buff *s = &pool[used++];
 assert(used <= 700);
 s->data = (unsigned char *)&s->frame;
 s->frame.can_id = id; s->frame.len = (u8)len;
 memset(s->frame.data, fill, len);
 return s;
}
/* Send one frame that must leave: returns its skb, by_wire[] remembers it. */
static struct sk_buff *send(struct net_device *n, canid_t id, unsigned len, u8 fill)
{
 struct sk_buff *s = frame(id, len, fill);
 unsigned before = nwire;
 assert(xl_xmit(s, n) == NETDEV_TX_OK && !s->freed && nwire == before + 1);
 by_wire[before] = s;
 return s;
}
/* The device confirms the transmit record with the same bytes and a time stamp. */
static int receipt(unsigned w) { u8 r[24]; memcpy(r, wire[w], 24); r[4] = (u8)(w + 1); return record(&x, r); }

int main(void)
{
 struct usb_device usb = {0};
 struct net_device n0 = {0}, n1 = {0};
 struct xl_chan c0 = {.index = 0}, c1 = {.index = 1}, *c = &c1;
 struct net_device *n = &n1;
 struct sk_buff *s;
 unsigned i, j, base, dropped;
 u8 r[24];
 x.usb = &usb; x.net[0] = &n0; x.net[1] = &n1;
 n0.priv = &c0; n1.priv = &c1; c0.net = &n0; c1.net = &n1; c0.xl = &x; c1.xl = &x;

 /* A channel that does not run takes nothing. */
 s = frame(0x123, 8, 0x11);
 assert(xl_xmit(s, n) == NETDEV_TX_OK && s->freed == 1 && n->stats.tx_dropped == 1 && !nwire && !live_urbs);
 c->active = true; open_tx(c);
 /* A listening channel never transmits. */
 c->can.ctrlmode = CAN_CTRLMODE_LISTENONLY;
 s = frame(0x123, 8, 0x11);
 assert(xl_xmit(s, n) == NETDEV_TX_OK && s->freed == 1 && n->stats.tx_dropped == 2 && !nwire && !tx_open_frames(c));
 c->can.ctrlmode = 0;
 /* An skb the CAN core rejected and freed: nothing else happens. */
 invalid = true; s = frame(0x123, 8, 0x11);
 assert(xl_xmit(s, n) == NETDEV_TX_OK && s->freed == 1 && n->stats.tx_dropped == 2 && !nwire && !tx_open_frames(c));
 invalid = false;

 /* The window: the frames leave at once and in order, each with the tag of its slot. */
 jiffies = 1000;
 for (i = 0; i < XL_TX_WINDOW; i++) {
  assert(!n->stopped);
  s = send(n, 0x100 + i, i % 9, (u8)(i + 1));
  assert(wire_ep[i] == 4 && wire[i][0] == 1 && wire[i][1] == 1);
  assert(get_unaligned_le16(wire[i] + 2) == (XL_TX_TAG | i));
  assert(get_unaligned_le32(wire[i] + 10) == 0x100 + i && wire[i][14] == i % 9 && wire[i][15] == 1);
  for (j = 0; j < 8; j++) assert(wire[i][16 + j] == (j < i % 9 ? (u8)(i + 1) : 0));
  for (j = 4; j < 10; j++) assert(!wire[i][j]);
  assert(c->can.echo_skb[i] == s && tx_open_frames(c) == i + 1 && ninflight == i + 1);
  jiffies++;
 }
 /* The queue stops with the last free slot; the deadline belongs to the oldest frame. */
 assert(n->stopped && stops == 1 && c->deadline == 1000 + 5 * HZ);
 /* Full: the frame stays with the caller. */
 s = frame(0x7ff, 1, 0xee);
 assert(xl_xmit(s, n) == NETDEV_TX_BUSY && !s->freed && nwire == XL_TX_WINDOW && tx_open_frames(c) == XL_TX_WINDOW);
 assert(live_urbs == XL_TX_WINDOW && live_buffers == XL_TX_WINDOW);
 /* The URBs complete. The ring is not theirs: the frames stay open. */
 while (ninflight) complete_oldest(0);
 assert(tx_open_frames(c) == XL_TX_WINDOW && !c->tx_status && !live_urbs && !live_buffers);

 /* Receipts in the order of transmission. */
 jiffies = 2000;
 assert(receipt(0) == 0 && tx_open_frames(c) == XL_TX_WINDOW - 1 && !n->stopped && wakes == 1);
 assert(by_wire[0]->echoed == 1 && by_wire[0]->stamp.hwtstamp == 1 && !c->can.echo_skb[0]);
 assert(c->deadline == 2000 + 5 * HZ && n->stats.tx_packets == 1 && n->stats.tx_bytes == 0);
 /* The receipt of the frame after the oldest: rejected, the ring stays as it is and the channel
  * is marked for a restart by the worker. The transfer goes on: no error is returned. */
 assert(receipt(2) == 0 && errors == 1 && c->tx_resync);
 assert(tx_open_frames(c) == XL_TX_WINDOW - 1 && !by_wire[2]->echoed && n->stats.tx_packets == 1);
 /* Until that restart every receipt is passed over, the fitting one as well. */
 assert(receipt(1) == 0 && errors == 1 && tx_open_frames(c) == XL_TX_WINDOW - 1 && !by_wire[1]->echoed);
 c->tx_resync = false;
 /* The tag of the oldest frame with other data, another identifier, another length. */
 memcpy(r, wire[1], 24); r[16] ^= 1; assert(record(&x, r) == 0 && c->tx_resync); c->tx_resync = false;
 memcpy(r, wire[1], 24); r[10] ^= 1; assert(record(&x, r) == 0 && c->tx_resync); c->tx_resync = false;
 memcpy(r, wire[1], 24); r[14] = 2; assert(record(&x, r) == 0 && c->tx_resync); c->tx_resync = false;
 /* The frame of the oldest slot under a foreign tag. */
 memcpy(r, wire[1], 24); r[2] = 0x06; assert(record(&x, r) == 0 && c->tx_resync); c->tx_resync = false;
 assert(errors == 5 && tx_open_frames(c) == XL_TX_WINDOW - 1 && !by_wire[1]->echoed && !by_wire[1]->freed);
 /* A receipt that fits sets the count of restarts back. */
 c->tx_restarts = 2;
 assert(receipt(1) == 0 && n->stats.tx_packets == 2 && n->stats.tx_bytes == 1 && !c->tx_restarts && !c->tx_resync);

 /* The ring runs through its slots several times, 30 frames stay open. */
 for (i = 0; i < 200; i++) {
  s = send(n, CAN_EFF_FLAG | (0x18000000 + i), 8, (u8)i);
  assert(get_unaligned_le16(wire[nwire - 1] + 2) == (XL_TX_TAG | (nwire - 1) % XL_TX_WINDOW));
  assert(get_unaligned_le32(wire[nwire - 1] + 10) == (CAN_EFF_FLAG | (0x18000000 + i)));
  assert(c->can.echo_skb[(nwire - 1) % XL_TX_WINDOW] == s);
  complete_oldest(0);
  assert(tx_open_frames(c) == XL_TX_WINDOW - 1);
  assert(receipt(2 + i) == 0 && tx_open_frames(c) == XL_TX_WINDOW - 2);
 }
 /* A remote frame: flags 0x05, no data, the receipt carries no data to compare. */
 s = send(n, CAN_RTR_FLAG | 0x321, 4, 0x55);
 assert(get_unaligned_le32(wire[nwire - 1] + 10) == 0x321 && wire[nwire - 1][14] == 4 && wire[nwire - 1][15] == 5);
 for (j = 0; j < 8; j++) assert(!wire[nwire - 1][16 + j]);
 complete_oldest(0);
 for (i = 202; i < nwire; i++) assert(receipt(i) == 0);
 assert(!tx_open_frames(c) && !n->stopped && n->stats.tx_packets == nwire);
 for (i = 0; i < nwire; i++) assert(by_wire[i]->echoed == 1 && !by_wire[i]->freed);
 for (i = 0; i < XL_TX_WINDOW; i++) assert(!c->can.echo_skb[i]);
 /* A receipt without an open frame. */
 errors = 0;
 assert(receipt(nwire - 1) == 0 && errors == 1 && c->tx_resync);
 c->tx_resync = false; errors = 0;
 /* The overrun flag of the device: the record is handled all the same. */
 send(n, 0x4a, 1, 7); complete_oldest(0);
 memcpy(r, wire[nwire - 1], 24); r[1] |= 0x80; r[4] = 9;
 assert(record(&x, r) == 0 && !tx_open_frames(c) && n->stats.rx_over_errors == 1 && !errors && !c->tx_resync);
 assert(by_wire[nwire - 1]->echoed == 1);

 /* A raw DLC of 9..15 belongs to a frame of eight bytes (len8_dlc). With cc-len8-dlc the transmit
  * record carries it and the receipt must carry it as well; without the mode both carry 8.
  * Data and remote frames. */
 for (i = 0; i < 4; i++) for (j = 9; j <= 15; j++) {
  bool mode = i & 1, rtr = i & 2;
  unsigned w = nwire, packets = n->stats.tx_packets, bytes = n->stats.tx_bytes, k;
  u8 dlc = mode ? (u8)j : 8;
  c->can.ctrlmode = mode ? CAN_CTRLMODE_CC_LEN8_DLC : 0;
  s = frame((rtr ? CAN_RTR_FLAG : 0) | (0x500 + j), 8, (u8)(0xa0 + j)); s->frame.len8_dlc = (u8)j;
  assert(xl_xmit(s, n) == NETDEV_TX_OK && !s->freed && nwire == w + 1);
  by_wire[w] = s;
  assert(get_unaligned_le16(wire[w] + 2) == (XL_TX_TAG | w % XL_TX_WINDOW));
  assert(get_unaligned_le32(wire[w] + 10) == 0x500 + j && wire[w][14] == dlc && wire[w][15] == (rtr ? 5 : 1));
  for (k = 0; k < 8; k++) assert(wire[w][16 + k] == (rtr ? 0 : (u8)(0xa0 + j)));
  complete_oldest(0);
  assert(tx_open_frames(c) == 1 && c->can.echo_skb[w % XL_TX_WINDOW] == s);
  /* The other DLC of the same length does not fit: 8 for a raw DLC, the raw DLC for 8. */
  memcpy(r, wire[w], 24); r[14] = mode ? 8 : (u8)j;
  assert(record(&x, r) == 0 && errors == 1 && c->tx_resync && tx_open_frames(c) == 1 && !s->echoed);
  c->tx_resync = false; errors = 0;
  /* The eighth data byte of the receipt is compared. */
  if (!rtr) {
   memcpy(r, wire[w], 24); r[23] ^= 1;
   assert(record(&x, r) == 0 && errors == 1 && c->tx_resync && tx_open_frames(c) == 1 && !s->echoed);
   c->tx_resync = false; errors = 0;
  }
  assert(receipt(w) == 0 && !errors && !c->tx_resync && !tx_open_frames(c) && s->echoed == 1 && !s->freed);
  assert(n->stats.tx_packets == packets + 1 && n->stats.tx_bytes == bytes + (rtr ? 0 : 8));
 }
 /* len8_dlc counts only as 9..15 beside a length of 8: otherwise the record carries the length. */
 c->can.ctrlmode = CAN_CTRLMODE_CC_LEN8_DLC;
 {
  static const u8 odd[][2] = { {8, 0}, {8, 8}, {8, 16}, {8, 255}, {7, 9}, {4, 15}, {0, 9} };
  for (i = 0; i < sizeof(odd) / sizeof(odd[0]); i++) {
   unsigned w = nwire, k;
   s = frame(0x540 + i, odd[i][0], 0x33); s->frame.len8_dlc = odd[i][1];
   assert(xl_xmit(s, n) == NETDEV_TX_OK && !s->freed && nwire == w + 1);
   by_wire[w] = s;
   assert(wire[w][14] == odd[i][0] && wire[w][15] == 1);
   for (k = 0; k < 8; k++) assert(wire[w][16 + k] == (k < (unsigned)odd[i][0] ? 0x33 : 0));
   complete_oldest(0);
   assert(receipt(w) == 0 && !errors && !c->tx_resync && !tx_open_frames(c) && s->echoed == 1);
  }
 }
 c->can.ctrlmode = 0;

 /* No memory for the URB or its buffer, no echo slot: the frame is dropped, nothing leaves. */
 base = nwire; dropped = n->stats.tx_dropped;
 urb_fail = true; s = frame(0x10, 1, 1);
 assert(xl_xmit(s, n) == NETDEV_TX_OK && s->freed == 1);
 urb_fail = false; buffer_fail = true; s = frame(0x10, 1, 1);
 assert(xl_xmit(s, n) == NETDEV_TX_OK && s->freed == 1);
 buffer_fail = false; echo_fail = true; s = frame(0x10, 1, 1);
 assert(xl_xmit(s, n) == NETDEV_TX_OK && s->freed == 1);
 echo_fail = false;
 assert(nwire == base && n->stats.tx_dropped == dropped + 3 && !tx_open_frames(c) && !c->tx_status);
 assert(!live_urbs && !live_buffers && !n->stopped);
 /* The USB core refuses the URB: the echo slot is given back, the status waits for the worker. */
 submit_result = -EPIPE; s = frame(0x10, 1, 1);
 assert(xl_xmit(s, n) == NETDEV_TX_OK && s->freed == 1 && c->tx_status == -EPIPE);
 submit_result = -ENODEV; s = frame(0x10, 1, 1);
 assert(xl_xmit(s, n) == NETDEV_TX_OK && s->freed == 1 && c->tx_status == -EPIPE); /* the first failure stays */
 submit_result = 0;
 assert(nwire == base && n->stats.tx_dropped == dropped + 5 && !tx_open_frames(c) && !live_urbs && !live_buffers);
 for (i = 0; i < XL_TX_WINDOW; i++) assert(!c->can.echo_skb[i]);

 /* A transmit URB that fails on its way is noted, a second failure does not replace it. */
 open_tx(c);
 assert(!c->tx_status);
 send(n, 0x20, 2, 2); send(n, 0x21, 2, 2);
 complete_oldest(-EPROTO); assert(c->tx_status == -EPROTO);
 complete_oldest(-EILSEQ); assert(c->tx_status == -EPROTO && tx_open_frames(c) == 2);
 /* cancel_tx: open frames end as dropped, the ring starts again. */
 dropped = n->stats.tx_dropped;
 cancel_tx(c);
 assert(!tx_open_frames(c) && !c->tx_status && !c->tx_open && n->stats.tx_dropped == dropped + 2);
 assert(by_wire[nwire - 1]->freed == 1 && by_wire[nwire - 2]->freed == 1 && !by_wire[nwire - 1]->echoed);

 /* Channel stop with open frames: URBs back first, then 0x20, 0x19, the flush record, the filter. */
 open_tx(c); kills = 0; trail[0] = 0;
 base = nwire;
 for (i = 0; i < 5; i++) send(n, 0x300 + i, 8, (u8)i);
 complete_oldest(0); complete_oldest(0);
 assert(ninflight == 3);
 assert(stop_hw(c) == 0 && !strcmp(trail, " K C20 C19 F4 C22"));
 assert(kills == 3 && !ninflight && !c->tx_status && !live_urbs && !live_buffers);
 assert(flushed[0] == 0x0e && flushed[1] == 1);
 for (j = 2; j < 24; j++) assert(!flushed[j]);
 /* No frame is taken from now on; the open frames wait for cancel_tx. */
 assert(!c->tx_open && tx_open_frames(c) == 5);
 s = frame(0x10, 1, 1); dropped = n->stats.tx_dropped;
 assert(xl_xmit(s, n) == NETDEV_TX_OK && s->freed == 1 && nwire == base + 5);
 c->active = false;
 cancel_tx(c);
 assert(!tx_open_frames(c) && n->stats.tx_dropped == dropped + 1 + 5);
 for (i = 0; i < 5; i++) assert(by_wire[base + i]->freed == 1 && !by_wire[base + i]->echoed);
 /* A receipt that was on its way and the answer to the flush record: passed over. */
 errors = 0;
 assert(receipt(base) == 0 && !errors);
 memset(r, 0, 24); r[0] = 0x0e; r[1] = 1;
 assert(record(&x, r) == 0);
 c->active = true;
 assert(record(&x, r) == 0 && !errors);

 /* A channel whose start was refused: the stop goes without the flush record. */
 trail[0] = 0;
 assert(stop_channel(c, false) == 0 && !strcmp(trail, " K C20 C19 C22"));
 /* A failing step ends the stop and is passed on. */
 trail[0] = 0; fail_op = 0x20;
 assert(stop_hw(c) == -EIO && !strcmp(trail, " K C20"));
 trail[0] = 0; fail_op = 0x19;
 assert(stop_hw(c) == -EIO && !strcmp(trail, " K C20 C19"));
 trail[0] = 0; fail_op = 0x22;
 assert(stop_hw(c) == -EIO && !strcmp(trail, " K C20 C19 F4 C22"));
 trail[0] = 0; fail_op = 0; bulk_result = -ETIMEDOUT; errors = 0;
 assert(stop_hw(c) == -ETIMEDOUT && !strcmp(trail, " K C20 C19 F4") && errors == 1);
 trail[0] = 0; bulk_result = 0; bulk_actual = 12;
 assert(stop_hw(c) == -EIO && !strcmp(trail, " K C20 C19 F4") && errors == 2);
 bulk_actual = 24;
 /* A faulted device gets no flush record. */
 trail[0] = 0; x.fault = true;
 assert(stop_hw(c) == -ENODEV && !strcmp(trail, " K C20 C19"));
 /* Neither does it take frames. */
 open_tx(c);
 s = frame(0x10, 1, 1);
 assert(xl_xmit(s, n) == NETDEV_TX_OK && s->freed == 1);
 x.fault = false; x.dead = true;
 s = frame(0x10, 1, 1);
 assert(xl_xmit(s, n) == NETDEV_TX_OK && s->freed == 1);
 x.dead = false;
 cancel_tx(c);

 /* Channel 1 uses endpoint 3 and channel byte 0. */
 c0.active = true; open_tx(&c0); base = nwire; trail[0] = 0;
 send(&n0, 0x55, 3, 9);
 assert(wire_ep[base] == 3 && wire[base][1] == 0 && get_unaligned_le16(wire[base] + 2) == XL_TX_TAG);
 assert(receipt(base) == 0 && n0.stats.tx_packets == 1 && tx_open_frames(c) == 0);
 assert(stop_hw(&c0) == 0 && !strcmp(trail, " K C20 C19 F3 C22") && flushed[0] == 0x0e && flushed[1] == 0);
 cancel_tx(&c0);

 /* Bus-off with open frames: queue off, the channel stop with the flush record, the open
  * frames dropped; only then the state change and the notification of the CAN core. */
 open_tx(c); n->stopped = false;
 base = nwire; trail[0] = 0; kills = 0; dropped = n->stats.tx_dropped;
 for (i = 0; i < 7; i++) send(n, 0x400 + i, 8, (u8)i);
 complete_oldest(0);
 c->pending_can_error = true; c->bec_valid = true; c->diagnostic_armed = true;
 c->can.state = CAN_STATE_ERROR_PASSIVE;
 /* cancel_tx() takes the URBs back once more: nothing is left by then. */
 assert(enter_bus_off(c) == 0 && !strcmp(trail, " K C20 C19 F4 C22 K"));
 assert(kills == 6 && !ninflight && !live_urbs && !live_buffers);
 assert(!c->active && !c->tx_open && !tx_open_frames(c) && n->stats.tx_dropped == dropped + 7);
 for (i = 0; i < 7; i++) assert(by_wire[base + i]->freed == 1 && !by_wire[base + i]->echoed);
 for (i = 0; i < XL_TX_WINDOW; i++) assert(!c->can.echo_skb[i]);
 assert(n->stopped && carriers_off == 1 && !c->pending_can_error && !c->bec_valid && !c->diagnostic_armed);
 assert(c->can.state == CAN_STATE_BUS_OFF && state_changes == 1 && bus_offs == 1 && delivered == 1);
 /* A bus-off channel takes nothing; a second bus-off record and a late receipt change nothing. */
 s = frame(0x10, 1, 1);
 assert(xl_xmit(s, n) == NETDEV_TX_OK && s->freed == 1 && nwire == base + 7);
 trail[0] = 0; errors = 0;
 assert(enter_bus_off(c) == 0 && !trail[0] && bus_offs == 1 && state_changes == 1);
 assert(receipt(base + 1) == 0 && !errors && n->stats.tx_dropped == dropped + 8);
 /* No memory for the error frame: the state changes all the same. */
 c->can.state = CAN_STATE_ERROR_ACTIVE; c->active = true; open_tx(c);
 err_skb_fail = true; base = n->stats.rx_dropped;
 assert(enter_bus_off(c) == 0 && c->can.state == CAN_STATE_BUS_OFF && bus_offs == 2);
 assert(n->stats.rx_dropped == base + 1 && delivered == 1);
 err_skb_fail = false;
 /* A stop that fails: no bus-off is published, the caller stops the device and ends the frames. */
 c->can.state = CAN_STATE_ERROR_ACTIVE; c->active = true; open_tx(c);
 base = nwire; send(n, 0x500, 1, 1);
 trail[0] = 0; fail_op = 0x19;
 assert(enter_bus_off(c) == -EIO && !strcmp(trail, " K C20 C19") && bus_offs == 2 && state_changes == 2);
 assert(c->active && c->can.state == CAN_STATE_ERROR_ACTIVE && tx_open_frames(c) == 1 && !c->tx_open && !ninflight);
 fail_op = 0;
 cancel_tx(c);
 assert(by_wire[base]->freed == 1);

 /* A channel stopped after an error ends its open frames the same way. */
 open_tx(c); c->pending_can_error = true;
 base = nwire; dropped = n->stats.tx_dropped; trail[0] = 0; warnings = 0;
 for (i = 0; i < 3; i++) send(n, 0x600 + i, 2, 3);
 assert(halt_channel(c, "test") == 0 && !strcmp(trail, " K C20 C19 F4 C22 K"));
 assert(!c->active && !c->tx_open && !tx_open_frames(c) && n->stats.tx_dropped == dropped + 3);
 assert(!c->pending_can_error && c->can.state == CAN_STATE_STOPPED && warnings == 1 && bus_offs == 2);
 assert(!strcmp(warning, "channel 2 stopped: test; down/up required\n"));
 for (i = 0; i < 3; i++) assert(by_wire[base + i]->freed == 1 && !by_wire[base + i]->echoed);
 c->active = true; open_tx(c); base = nwire; send(n, 0x700, 1, 1);
 trail[0] = 0; fail_op = 0x20;
 assert(halt_channel(c, "test") == -EIO && c->active && tx_open_frames(c) == 1 && warnings == 1);
 fail_op = 0;
 cancel_tx(c);

 assert(!live_urbs && !live_buffers && !lockdepth && !ninflight);
 return 0;
}
'''
with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp)
    (path / 'tx.c').write_text(defines + prefix + hooks + ring + stop + halt + busoff + receipt + xmit + checks)
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-fsanitize=undefined',
                    '-fno-sanitize-recover=all', str(path / 'tx.c'), '-o', str(path / 'tx')], check=True)
    subprocess.run([str(path / 'tx')], check=True)
print('PASS: transmit window, slot tags, receipts in order, rejected receipts, overrun flag, raw DLC 9..15, '
      'failed and refused URBs, channel stop with flush record, cancelled frames, bus-off and halt with open frames')
