"""Compile the actual fault handling, channel restart and device recovery against stubs.

First program: fault_device(), restart_channel(), rx_overrun(), the recovery
of the worker with its attempts and both reset callbacks. Second program: the
channel stop and the emptying of the event endpoint before firmware found
running is set up.
"""
from pathlib import Path
import re
import subprocess
import tempfile

source = (Path(__file__).resolve().parents[1] / 'kernel/cancasexl.c').read_text()


def cut(start, end):
    return source[source.index(start):source.index(end)]


defines = ''.join(re.findall(r'^#define XL_(?:TX_RESTARTS|RECOVER_ATTEMPTS|RECOVER_SECONDS) .*\n', source, re.M))
assert defines.count('#define') == 3
# The fault injection of development builds is compiled out, as in the installed module.
marker = '#else /* no fault injection */'
hooks = source[source.index(marker) + len(marker):source.index('#endif /* XL_TEST */')]
fault = cut('/* io held. The device takes no further command', '/* io held. The firmware refused')
restart = cut('/* io held, worker only: drain() reads the event endpoint.', '/* Firmware 8.7.16: Windows ASC/USB comparison')
overrun = cut('/* Bit 7 of the channel byte', 'static int record(')
warm = cut('/* Events nobody read are read and dropped', '/* cold: the firmware was started a moment ago')
recovery = cut('/* Answers to commands of the time before the fault', 'static int xl_probe(')

prefix = r'''
#include <assert.h>
#include <errno.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <linux/can.h>
#include <linux/can/error.h>
#include <linux/can/netlink.h>
typedef uint8_t u8;
#define HZ 100
enum { XL_RUNTIME, XL_BOOTCODE };
enum { USB_STATE_NOTATTACHED, USB_STATE_CONFIGURED };
static unsigned long jiffies = 100000;
#define msecs_to_jiffies(ms) ((unsigned long)(ms) / 10)
#define time_after(a, b) ((long)((b) - (a)) < 0)

/* Order of the operations of one scenario. */
static char trail[256];
static void say(const char *fmt, ...)
{
 va_list ap;
 size_t n = strlen(trail);
 va_start(ap, fmt);
 trail[n++] = ' ';
 vsnprintf(trail + n, sizeof(trail) - n, fmt, ap);
 va_end(ap);
}

struct xl;
struct net_device { void *priv; bool present, carrier, stopped;
 struct { unsigned rx_over_errors, rx_errors, rx_packets, rx_bytes, rx_dropped; } stats; };
struct xl_chan {
 struct { enum can_state state; struct { unsigned restarts; } can_stats; } can;
 struct xl *xl; struct net_device *net; unsigned index; int berr_lock;
 bool bec_valid, active, closing, resume, tx_resync, pending_can_error, diagnostic_armed;
 unsigned tx_restarts;
};
struct usb_device { int dev, state; };
struct usb_interface { struct xl *data; };
struct xl { struct usb_device *usb; struct usb_interface *intf; struct net_device *net[2]; int io;
 bool dead, fault, ready, recover, reset_pending, self_reset;
 unsigned long recover_at, recover_since; unsigned recover_attempts; u8 reply[512]; };
#define netdev_priv(n) ((struct xl_chan *)(n)->priv)
#define usb_get_intfdata(i) ((i)->data)
static int locked;
static void mutex_lock(int *m) { assert(!*m); *m = 1; locked++; }
static void mutex_unlock(int *m) { assert(*m); *m = 0; locked--; }
#define spin_lock_irqsave(l, f) ((void)(l), (f) = 0)
#define spin_unlock_irqrestore(l, f) ((void)(l), (void)(f))
static int errors, warnings, infos;
static char last_error[200], last_warning[200];
#define dev_err(dev, ...) ((void)(dev), errors++, snprintf(last_error, sizeof(last_error), __VA_ARGS__))
#define dev_warn(dev, ...) ((void)(dev), warnings++, snprintf(last_warning, sizeof(last_warning), __VA_ARGS__))
#define dev_warn_ratelimited(dev, ...) ((void)(dev), warnings++)
#define dev_info(dev, ...) ((void)(dev), infos++)

/* Network side. */
static void netif_device_detach(struct net_device *n) { n->present = false; }
static void netif_device_attach(struct net_device *n) { say("A%u", netdev_priv(n)->index + 1); n->present = true; }
static void netif_carrier_off(struct net_device *n) { n->carrier = false; }
static void netif_carrier_on(struct net_device *n) { assert(netdev_priv(n)->active); n->carrier = true; }
static void netif_tx_disable(struct net_device *n) { n->stopped = true; }
static void netif_wake_queue(struct net_device *n) { assert(netdev_priv(n)->active); n->stopped = false; }
static void cancel_tx(struct xl_chan *c) { say("c%u", c->index + 1); }
struct sk_buff { struct can_frame frame; struct xl_chan *c; };
static struct sk_buff err_skb[2];
static bool err_skb_fail;
static struct sk_buff *alloc_can_err_skb(struct net_device *n, struct can_frame **cf)
{
 struct xl_chan *c = n->priv;
 struct sk_buff *s = &err_skb[c->index];
 if (err_skb_fail) return NULL;
 memset(s, 0, sizeof(*s));
 s->frame.can_id = CAN_ERR_FLAG; s->frame.len = CAN_ERR_DLC; s->c = c;
 *cf = &s->frame;
 return s;
}
/* Error frame: channel, error class, data[1]. */
static void netif_rx(struct sk_buff *s)
{
 say("E%u:%x:%02x", s->c->index + 1, s->frame.can_id & ~CAN_ERR_FLAG, s->frame.data[1]);
}

/* Channel operations. */
static int stop_result, drain_result, start_result[2], halt_result;
static bool refused_fault;
static struct xl_chan *restarting;
static int stop_hw(struct xl_chan *c) { say("T%u", c->index + 1); return stop_result; }
/* The events on their way are read while the channel counts as stopped. */
static int drain(struct xl *x) { (void)x; assert(restarting && !restarting->active); say("D"); return drain_result; }
static int start_hw(struct xl_chan *c) { assert(!c->active && !c->xl->fault); say("S%u", c->index + 1); return start_result[c->index]; }
static int start_refused(struct xl_chan *c) { say("R%u", c->index + 1); if (refused_fault) c->xl->fault = true; return -EINVAL; }
static void open_tx(struct xl_chan *c) { assert(c->active); say("O%u", c->index + 1); }
static int halt_channel(struct xl_chan *c, const char *reason)
{
 say("H%u:%s", c->index + 1, reason);
 if (!halt_result) { c->active = false; c->can.state = CAN_STATE_STOPPED; }
 return halt_result;
}

/* Device side of the recovery. */
static struct xl x;
static unsigned late_replies;
static int query_result, init_result[2], lock_result, reset_result, prepare_result;
static bool prepare_cold;
static int xl_pre_reset(struct usb_interface *intf);
static int xl_post_reset(struct usb_interface *intf);
static int usb_rcvbulkpipe(struct usb_device *u, int ep) { (void)u; return 0x80 | ep; }
static int usb_bulk_msg(struct usb_device *u, int pipe, void *buf, int len, int *actual, int timeout)
{
 (void)u; (void)buf;
 assert(pipe == 0x81 && len == 512 && timeout == 100 && x.io);
 say("r");
 if (late_replies) { late_replies--; *actual = 6; return 0; }
 return -ETIMEDOUT;
}
static int query_firmware(struct xl *d) { assert(!d->fault && d->io); say("Q"); return query_result; }
/* A failing command faults the device, as command() does. Identity and licenses are read by the probe only. */
static int init_runtime(struct xl *d, bool cold, bool first)
{
 assert(!d->fault && !first && d->io);
 say(cold ? "Ic" : "Iw");
 if (init_result[cold]) d->fault = true;
 return init_result[cold];
}
static int usb_lock_device_for_reset(struct usb_device *u, struct usb_interface *i) { (void)u; assert(i == x.intf); say("L"); return lock_result; }
/* The USB core calls the reset callbacks of the driver: they stand back and do not take io, which the worker holds. */
static int usb_reset_device(struct usb_device *u)
{
 (void)u;
 assert(x.self_reset && x.io && !x.fault);
 say("X");
 assert(xl_pre_reset(x.intf) == 0 && xl_post_reset(x.intf) == 0 && !x.reset_pending && !x.fault);
 return reset_result;
}
static int prepare_firmware(struct xl *d, bool *cold)
{
 assert(d->self_reset && !d->fault);
 say("P");
 if (!prepare_result) *cold = prepare_cold;
 return prepare_result;
}
#define usb_unlock_device(u) ((void)(u), say("U"))
'''

checks = r'''
static struct usb_device usb;
static struct usb_interface intf;
static struct net_device n0, n1;
static struct xl_chan c0, c1;
static void clear(void) { trail[0] = 0; errors = warnings = infos = 0; last_error[0] = last_warning[0] = 0; }
/* A probed device with both channels down. */
static void setup(void)
{
 memset(&x, 0, sizeof(x)); memset(&n0, 0, sizeof(n0)); memset(&n1, 0, sizeof(n1));
 memset(&c0, 0, sizeof(c0)); memset(&c1, 0, sizeof(c1));
 usb.state = USB_STATE_CONFIGURED; intf.data = &x;
 x.usb = &usb; x.intf = &intf; x.net[0] = &n0; x.net[1] = &n1; x.ready = true;
 c0.xl = c1.xl = &x; c0.net = &n0; c1.net = &n1; c1.index = 1;
 n0.priv = &c0; n1.priv = &c1; n0.present = n1.present = true;
 c0.can.state = c1.can.state = CAN_STATE_STOPPED;
 stop_result = drain_result = halt_result = start_result[0] = start_result[1] = 0;
 refused_fault = false; restarting = NULL; err_skb_fail = false; late_replies = 0;
 query_result = XL_RUNTIME; init_result[0] = init_result[1] = lock_result = reset_result = prepare_result = 0;
 prepare_cold = false;
 clear();
}
static void up(struct xl_chan *c)
{
 c->active = true; c->can.state = CAN_STATE_ERROR_ACTIVE; c->net->carrier = true; c->net->stopped = false;
}
static void fault_now(int err) { mutex_lock(&x.io); fault_device(&x, err); mutex_unlock(&x.io); }
static void attempt(void) { clear(); mutex_lock(&x.io); recover_device(&x); mutex_unlock(&x.io); }
static int restart(struct xl_chan *c, const char *why, bool timeout)
{
 int ret;
 clear(); restarting = c;
 mutex_lock(&x.io); ret = restart_channel(c, why, timeout); mutex_unlock(&x.io);
 return ret;
}

int main(void)
{
 unsigned i;

 /* Device fault: both interfaces detached, the running channel marked, a bus-off channel keeps its state. */
 setup(); up(&c0); c1.can.state = CAN_STATE_BUS_OFF; c0.tx_resync = c0.pending_can_error = true;
 jiffies = 5000;
 fault_now(-EPROTO);
 assert(x.fault && x.recover && x.recover_at == 5025 && errors == 1 && strstr(last_error, "recovery follows"));
 assert(c0.resume && !c0.active && !n0.present && !n0.carrier && c0.can.state == CAN_STATE_STOPPED);
 assert(!c0.tx_resync && !c0.pending_can_error);
 assert(!c1.resume && !n1.present && c1.can.state == CAN_STATE_BUS_OFF);
 assert(!strcmp(trail, " c1 c2"));
 /* Raised again by a recovery attempt: no second message, the mark and the time stay. */
 jiffies = 6000;
 fault_now(-EIO);
 assert(errors == 1 && x.recover_at == 5025 && c0.resume && x.fault);
 /* A channel that is being taken down is not started again. */
 setup(); up(&c0); up(&c1); c1.closing = true;
 fault_now(-EIO);
 assert(c0.resume && !c1.resume && !c1.active);

 /* Channel restart after a missing receipt: stop, open frames dropped, events read, start, error frame. */
 setup(); up(&c0); up(&c1);
 c1.bec_valid = c1.pending_can_error = c1.diagnostic_armed = c1.tx_resync = true;
 c1.can.state = CAN_STATE_ERROR_PASSIVE;
 assert(restart(&c1, "TX receipt timeout", true) == 0 && !strcmp(trail, " T2 c2 D S2 O2 E2:101:00"));
 assert(c1.active && c1.can.state == CAN_STATE_ERROR_ACTIVE && c1.tx_restarts == 1 && c1.can.can_stats.restarts == 1);
 assert(!c1.bec_valid && !c1.pending_can_error && !c1.diagnostic_armed && !c1.tx_resync && !c1.resume);
 assert(!n1.stopped && n1.carrier && n1.present && n1.stats.rx_packets == 1 && n1.stats.rx_bytes == 8);
 assert(warnings == 1 && strstr(last_warning, "channel 2 restarted: TX receipt timeout (restart 1 of 3"));
 assert(c0.active && !c0.can.can_stats.restarts && !x.fault && !x.recover);
 /* After a rejected receipt the error frame carries CAN_ERR_RESTARTED alone. */
 assert(restart(&c1, "TX receipt rejected", false) == 0 && !strcmp(trail, " T2 c2 D S2 O2 E2:100:00") && c1.tx_restarts == 2);
 /* No memory for the error frame: the channel runs all the same. */
 err_skb_fail = true;
 assert(restart(&c1, "TX receipt timeout", true) == 0 && !strcmp(trail, " T2 c2 D S2 O2"));
 assert(c1.active && c1.tx_restarts == 3 && c1.can.can_stats.restarts == 3 && n1.stats.rx_dropped == 1);
 err_skb_fail = false;
 /* The fourth one without a receipt in between: the channel stays stopped. */
 c1.tx_resync = true;
 assert(restart(&c1, "TX receipt timeout", true) == 0 && !strcmp(trail, " H2:TX receipt timeout"));
 assert(!c1.active && !c1.tx_resync && c1.tx_restarts == 3 && c1.can.can_stats.restarts == 3 && !x.fault);
 /* A stop that fails there is passed on. */
 up(&c1); halt_result = -EIO;
 assert(restart(&c1, "TX receipt timeout", true) == -EIO && c1.active);
 halt_result = 0;
 /* record() sets the counter back with a receipt: the channel is restarted again. */
 c1.tx_restarts = 0;
 assert(restart(&c1, "TX receipt timeout", true) == 0 && c1.active && c1.tx_restarts == 1);

 /* The stop fails on USB: the channel still counts as running, the device fault marks it for the recovery. */
 setup(); up(&c1); stop_result = -ETIMEDOUT;
 assert(restart(&c1, "TX receipt timeout", true) == -ETIMEDOUT && !strcmp(trail, " T2") && c1.active && n1.stopped);
 fault_now(-ETIMEDOUT);
 assert(c1.resume && !c1.active && !c1.tx_restarts);
 /* Reading the events or the start fails: the stopped channel is marked for the recovery. */
 setup(); up(&c1); drain_result = -EPROTO;
 assert(restart(&c1, "TX receipt timeout", true) == -EPROTO && !strcmp(trail, " T2 c2 D"));
 assert(!c1.active && c1.resume && !c1.tx_restarts && !c1.can.can_stats.restarts);
 setup(); up(&c1); start_result[1] = -EPIPE;
 assert(restart(&c1, "TX receipt timeout", true) == -EPIPE && !strcmp(trail, " T2 c2 D S2") && !c1.active && c1.resume);
 /* The firmware refuses a setting of the start: the channel stays stopped, the device is not faulted. */
 setup(); up(&c1); start_result[1] = -EBADE;
 assert(restart(&c1, "TX receipt timeout", true) == 0 && !strcmp(trail, " T2 c2 D S2 R2"));
 assert(!c1.active && !c1.resume && !n1.carrier && n1.stopped && c1.can.state == CAN_STATE_STOPPED && !x.fault);
 assert(warnings == 1 && strstr(last_warning, "restart refused; down/up required"));
 /* Stopping it again failed on USB: device fault. */
 setup(); up(&c1); start_result[1] = -EBADE; refused_fault = true;
 assert(restart(&c1, "TX receipt timeout", true) == -EIO && x.fault);

 /* Overrun flag: counted and reported, the channel goes on. */
 setup(); up(&c0);
 rx_overrun(&c0);
 assert(n0.stats.rx_over_errors == 1 && n0.stats.rx_errors == 1 && n0.stats.rx_packets == 1 && n0.stats.rx_bytes == 8);
 assert(!strcmp(trail, " E1:4:01") && c0.active && !x.fault && warnings == 1);
 err_skb_fail = true; clear();
 rx_overrun(&c0);
 assert(n0.stats.rx_over_errors == 2 && n0.stats.rx_dropped == 1 && !trail[0]);
 err_skb_fail = false;
 /* A channel that does not run counts only. */
 c0.active = false; clear();
 rx_overrun(&c0);
 assert(n0.stats.rx_over_errors == 3 && n0.stats.rx_errors == 3 && n0.stats.rx_packets == 1 && !trail[0]);

 /* Recovery while the firmware answers: late answers read away, runtime set up, the channel
  * that ran started, both interfaces attached, CAN_ERR_RESTARTED for the started channel. */
 setup(); up(&c0); c0.tx_restarts = 2; jiffies = 10000;
 fault_now(-EPROTO);
 attempt();
 assert(!strcmp(trail, " r Q Iw S1 O1 A1 E1:100:00 A2"));
 assert(!x.fault && !x.recover && x.recover_attempts == 1 && x.recover_since == 10000 && !errors);
 assert(c0.active && !c0.resume && c0.can.state == CAN_STATE_ERROR_ACTIVE && c0.can.can_stats.restarts == 1);
 assert(!c0.tx_restarts && n0.present && n0.carrier && n0.stats.rx_packets == 1);
 assert(!c1.active && n1.present && !n1.carrier && c1.can.state == CAN_STATE_STOPPED && !c1.can.can_stats.restarts);
 setup(); fault_now(-EPROTO); late_replies = 2;
 attempt();
 assert(!strcmp(trail, " r r r Q Iw A1 A2") && !x.fault && !late_replies);

 /* No answer: USB reset, the firmware is loaded, the runtime is set up as after a cold start. */
 setup(); up(&c0); up(&c1);
 fault_now(-ETIMEDOUT);
 query_result = -ETIMEDOUT; prepare_cold = true;
 attempt();
 assert(!strcmp(trail, " r Q L X P U Ic S1 O1 S2 O2 A1 E1:100:00 A2 E2:100:00"));
 assert(!x.fault && !x.recover && !x.self_reset && c0.active && c1.active && !warnings);
 /* The boot code answers, as after a reset from outside: the firmware is loaded without a reset. */
 setup(); up(&c1);
 fault_now(-ECONNRESET);
 query_result = XL_BOOTCODE; prepare_cold = true;
 attempt();
 assert(!strcmp(trail, " r Q L P U Ic S2 O2 A1 A2 E2:100:00") && !x.fault);
 /* The firmware answers but the setup fails: USB reset. */
 setup(); up(&c0);
 fault_now(-EPROTO);
 init_result[0] = -ETIMEDOUT; prepare_cold = true;
 attempt();
 assert(!strcmp(trail, " r Q Iw L X P U Ic S1 O1 A1 E1:100:00 A2"));
 assert(!x.fault && !x.recover && warnings == 1 && strstr(last_warning, "without a USB reset failed"));
 /* Firmware that runs after the reset is set up as firmware found running. */
 setup(); fault_now(-EPROTO);
 query_result = -EPROTO;
 attempt();
 assert(!strcmp(trail, " r Q L X P U Iw A1 A2") && !x.fault);

 /* Attempts that fail: the device stays faulted and detached, the next attempt is due a second later. */
 setup(); up(&c0); jiffies = 15000;
 fault_now(-EPROTO);
 query_result = -ETIMEDOUT; lock_result = -EINTR;      /* an unbind holds the device lock */
 attempt();
 assert(!strcmp(trail, " r Q L c1 c2"));
 assert(x.fault && x.recover && x.recover_at == 15100 && errors == 1 && strstr(last_error, "recovery attempt 1 failed: -4"));
 assert(c0.resume && !c0.active && !n0.present && !x.self_reset);
 lock_result = 0; reset_result = -ENODEV; jiffies = 15100;
 attempt();
 assert(!strcmp(trail, " r Q L X U c1 c2") && x.fault && x.recover && x.recover_at == 15200 && !x.self_reset);
 reset_result = 0; prepare_result = -ENOENT;           /* no firmware image */
 attempt();
 assert(!strcmp(trail, " r Q L X P U c1 c2") && x.fault && x.recover && x.recover_attempts == 3);
 /* The start of the second channel fails on USB: the first one is stopped again and stays marked. */
 setup(); up(&c0); up(&c1);
 fault_now(-EPROTO);
 start_result[1] = -EPIPE;
 attempt();
 assert(!strcmp(trail, " r Q Iw S1 O1 S2 c1 c2"));
 assert(x.fault && x.recover && c0.resume && c1.resume && !c0.active && !n0.present && !n0.carrier);
 assert(!c0.can.can_stats.restarts && !n0.stats.rx_packets);
 start_result[1] = 0;
 attempt();
 assert(!strcmp(trail, " r Q Iw S1 O1 S2 O2 A1 E1:100:00 A2 E2:100:00") && !x.fault && x.recover_attempts == 2);
 assert(c0.can.can_stats.restarts == 1 && c1.can.can_stats.restarts == 1);
 /* The firmware refuses a setting of one channel: that channel stays stopped, the rest is recovered. */
 setup(); up(&c0); up(&c1);
 fault_now(-EPROTO);
 start_result[0] = -EBADE;
 attempt();
 assert(!strcmp(trail, " r Q Iw S1 R1 S2 O2 A1 A2 E2:100:00") && !x.fault && !x.recover);
 assert(!c0.active && !c0.resume && c0.can.state == CAN_STATE_STOPPED && !n0.carrier && n0.present && warnings == 1);
 assert(c1.active && n1.carrier);
 /* ... unless stopping it again failed on USB. */
 setup(); up(&c0);
 fault_now(-EPROTO);
 start_result[0] = -EBADE; refused_fault = true;
 attempt();
 assert(x.fault && x.recover && errors == 1);

 /* Three failed attempts, then nothing touches the device any more. */
 setup(); up(&c0); jiffies = 20000;
 fault_now(-EIO);
 query_result = -ETIMEDOUT; reset_result = -ENODEV;
 for (i = 1; i <= 3; i++) {
  attempt();
  assert(x.fault && x.recover && x.recover_attempts == i && x.recover_at == jiffies + HZ && c0.resume);
  jiffies += HZ;
 }
 attempt();
 assert(!trail[0] && x.fault && !x.recover && !c0.resume && errors == 1);
 assert(strstr(last_error, "3 recovery attempts within 60 s are used up; replug required"));
 assert(!n0.present && !n1.present && x.recover_attempts == 3);
 /* Attempts that succeed count as well: the fourth fault within the window is final. */
 setup(); up(&c0); jiffies = 30000;
 for (i = 1; i <= 3; i++) {
  fault_now(-EIO);
  attempt();
  assert(!x.fault && c0.active && x.recover_attempts == i && x.recover_since == 30000);
  jiffies += 10 * HZ;
 }
 fault_now(-EIO);
 attempt();
 assert(x.fault && !x.recover && !trail[0] && strstr(last_error, "replug required"));
 /* The window ends 60 s after its first attempt; the count starts anew then. */
 setup(); up(&c0); jiffies = 40000;
 for (i = 1; i <= 3; i++) { fault_now(-EIO); attempt(); jiffies += 10 * HZ; }
 jiffies = 40000 + 60 * HZ;
 fault_now(-EIO);
 attempt();
 assert(x.fault && !x.recover);                        /* the last tick of the window */
 setup(); up(&c0); jiffies = 40000;
 for (i = 1; i <= 3; i++) { fault_now(-EIO); attempt(); jiffies += 10 * HZ; }
 jiffies = 40000 + 60 * HZ + 1;
 fault_now(-EIO);
 attempt();
 assert(!x.fault && c0.active && x.recover_attempts == 1 && x.recover_since == jiffies);
 /* Unplugged: nothing is tried, the disconnect follows. */
 setup(); up(&c0); jiffies = 50000;
 fault_now(-EPROTO);
 usb.state = USB_STATE_NOTATTACHED;
 attempt();
 assert(!trail[0] && x.fault && x.recover && !x.recover_attempts && x.recover_at == 50100 && !errors);

 /* Reset callbacks. During the probe the interface carries no data yet. */
 setup(); intf.data = NULL;
 assert(xl_pre_reset(&intf) == 0 && xl_post_reset(&intf) == 0 && !locked);
 /* A reset from outside with a running channel: device fault, the recovery waits for the end of the reset. */
 setup(); up(&c1); jiffies = 60000;
 assert(xl_pre_reset(&intf) == 0 && !locked);
 assert(x.fault && x.recover && x.reset_pending && c1.resume && !n1.present && infos == 1 && errors == 1);
 jiffies = 60300;
 assert(xl_post_reset(&intf) == 0 && !locked && !x.reset_pending && x.recover_at == 60325);
 query_result = XL_BOOTCODE; prepare_cold = true;
 attempt();
 assert(!strcmp(trail, " r Q L P U Ic S2 O2 A1 A2 E2:100:00") && !x.fault && c1.active);
 /* During a pending recovery: no second message, the attempt waits as well. */
 setup(); up(&c0); jiffies = 61000;
 fault_now(-EIO);
 clear();
 assert(xl_pre_reset(&intf) == 0 && x.reset_pending && !errors && infos == 1 && c0.resume);
 jiffies = 61500;
 assert(xl_post_reset(&intf) == 0 && !x.reset_pending && x.recover_at == 61525);
 /* A device that was given up or is being removed is left alone. */
 setup(); x.fault = true;
 assert(xl_pre_reset(&intf) == 0 && xl_post_reset(&intf) == 0 && !x.recover && !x.reset_pending && !errors && !infos);
 setup(); x.dead = true;
 assert(xl_pre_reset(&intf) == 0 && xl_post_reset(&intf) == 0 && !x.fault && !x.reset_pending && !locked);
 return 0;
}
'''

warm_prefix = r'''
#include <assert.h>
#include <errno.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
typedef uint8_t u8;
#define HZ 100
#define RX_SIZE 65536
static unsigned long jiffies = 7000;
#define msecs_to_jiffies(ms) ((unsigned long)(ms) / 10)
#define time_before(a, b) ((long)((a) - (b)) < 0)
struct usb_device { int dev; };
struct xl { struct usb_device *usb; u8 rx[64]; };
static unsigned get_unaligned_le32(const u8 *p) { return p[0] | p[1] << 8 | p[2] << 16 | (unsigned)p[3] << 24; }
static int errors;
#define dev_err(dev, ...) ((void)(dev), errors++)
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
static int stop_result[2], flush_result[2];
static int simple(struct xl *x, unsigned op, unsigned ch, unsigned len)
{
 (void)x;
 assert(op == 0x19 && len == 4 && ch < 2);
 say("C%u", ch + 1);
 return stop_result[ch];
}
static int flush_tx(struct xl *x, unsigned ch) { (void)x; say("F%u", ch + 1); return flush_result[ch]; }
/* Event endpoint: the transfers of a script, then nothing. One read takes 20 ms. */
struct transfer { int ret, actual; unsigned count; };
static const struct transfer *script;
static unsigned nscript, pos, reads;
static bool endless;
static int usb_rcvbulkpipe(struct usb_device *u, int ep) { (void)u; return 0x80 | ep; }
static int usb_bulk_msg(struct usb_device *u, int pipe, void *buf, int len, int *actual, int timeout)
{
 u8 *p = buf;
 (void)u;
 assert(pipe == 0x82 && len == RX_SIZE && timeout == 20);
 reads++; jiffies += 2;
 if (pos < nscript || endless) {
  const struct transfer *t = &script[pos++ % nscript];
  for (int i = 0; i < 4; i++) p[i] = (u8)(t->count >> (8 * i));
  *actual = t->actual;
  return t->ret;
 }
 *actual = 0;
 return -ETIMEDOUT;
}
'''

warm_checks = r'''
static struct usb_device usb;
static struct xl x = { .usb = &usb };
static int run(const struct transfer *s, unsigned n, bool forever)
{
 script = s; nscript = n; endless = forever; pos = reads = 0; errors = 0; trail[0] = 0;
 return quiesce(&x);
}
int main(void)
{
 /* A full block, a single event, a pause, an empty transfer, a timeout that carried an event. */
 static const struct transfer busy[] = { { 0, 508, 21 }, { 0, 28, 1 }, { -ETIMEDOUT, 0, 0 }, { 0, 4, 0 },
                                         { -ETIMEDOUT, 28, 1 }, { -ETIMEDOUT, 0, 0 }, { 0, 4, 0 } };
 static const struct transfer broken[] = { { 0, 28, 1 }, { -EPROTO, 0, 0 } };
 static const struct transfer stream[] = { { 0, 28, 1 } };

 /* Both channels stopped and their queues emptied, then the endpoint is read until three reads
  * in a row bring no event. A timeout that carried an event is no pause. */
 assert(run(busy, 7, false) == 0 && !strcmp(trail, " C1 F1 C2 F2") && reads == 8 && !errors);
 /* A device without events: three reads. */
 assert(run(NULL, 0, false) == 0 && reads == 3);
 /* A refused stop: the channel does not run. Its queue is emptied all the same. */
 stop_result[0] = -EBADE;
 assert(run(NULL, 0, false) == 0 && !strcmp(trail, " C1 F1 C2 F2") && reads == 3);
 stop_result[0] = 0; stop_result[1] = -EBADE;
 assert(run(NULL, 0, false) == 0 && !strcmp(trail, " C1 F1 C2 F2"));
 /* A USB error ends it; nothing is read then. */
 stop_result[1] = -ETIMEDOUT;
 assert(run(NULL, 0, false) == -ETIMEDOUT && !strcmp(trail, " C1 F1 C2") && !reads);
 stop_result[1] = 0; flush_result[0] = -EPIPE;
 assert(run(NULL, 0, false) == -EPIPE && !strcmp(trail, " C1 F1") && !reads);
 flush_result[0] = 0; flush_result[1] = -EIO;
 assert(run(NULL, 0, false) == -EIO && !strcmp(trail, " C1 F1 C2 F2") && !reads);
 flush_result[1] = 0;
 /* A USB error of the event endpoint is passed on. */
 assert(run(broken, 2, false) == -EPROTO && reads == 2 && errors == 1);
 /* Events without end: given up after two seconds. */
 assert(run(stream, 1, true) == -ETIMEDOUT && reads == 100 && errors == 1);
 return 0;
}
'''

with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp)
    flags = ['cc', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-fsanitize=undefined', '-fno-sanitize-recover=all']
    programs = (('recovery', defines + prefix + hooks + fault + restart + overrun + recovery + checks),
                ('warm', warm_prefix + warm + warm_checks))
    for name, text in programs:
        (path / f'{name}.c').write_text(text)
        subprocess.run(flags + [str(path / f'{name}.c'), '-o', str(path / name)], check=True)
        subprocess.run([str(path / name)], check=True)
print('PASS: device fault, channel restart with its limit, overrun flag, recovery with and without USB reset, '
      'attempts and window, reset callbacks, channel stop and event discard before the warm setup')
