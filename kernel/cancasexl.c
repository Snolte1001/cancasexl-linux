// SPDX-License-Identifier: GPL-2.0
/* Experimental CANcase XL driver, firmware 8.7.16.
 * USB protocol derived from this project's validated Python implementation.
 * Classical CAN only: the hardware has no CAN FD.
 *
 * The device starts in boot code and keeps its firmware in RAM. The probe
 * loads the image with request_firmware() when the boot code answers.
 *
 * A device fault detaches both interfaces and the worker brings the device
 * back: without a USB reset while the firmware answers, with a reset and a
 * new firmware load otherwise (recover_device).
 */
#include <linux/module.h>
#include <linux/usb.h>
#include <linux/firmware.h>
#include <linux/kthread.h>
#include <linux/mutex.h>
#include <linux/can/dev.h>
#include <linux/can/length.h>
#include <linux/can/skb.h>
#include <linux/can/error.h>
#include <linux/delay.h>
#include <linux/version.h>
#include <linux/ethtool.h>
#include <linux/net_tstamp.h>
#include <linux/uaccess.h>
#include <linux/sockios.h>
#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 12, 0)
#include <linux/unaligned.h>
#else
#include <asm/unaligned.h>
#endif
#if LINUX_VERSION_CODE >= KERNEL_VERSION(5, 11, 0)
#include <crypto/sha2.h>
#else
#include <crypto/sha.h>
#endif

#include "license_decode.h"

#define RX_SIZE 65536
/* RAM image of firmware 8.7.16, taken from vcasexl.sys by the installer. */
#define XL_FIRMWARE "cancasexl/cancasexl-8.7.16.bin"
#define XL_FIRMWARE_SIZE 145738
#define XL_FIRMWARE_BASE 0x15000
#define XL_FIRMWARE_CHUNK 1265
MODULE_FIRMWARE(XL_FIRMWARE);
static const u8 xl_firmware_sha256[32] = {
 0x52, 0xf4, 0x48, 0xab, 0x74, 0x0b, 0xd1, 0xf3, 0x28, 0xcf, 0xcd, 0x4c, 0xaf, 0xbc, 0x14, 0x23,
 0x15, 0xb9, 0x38, 0xa0, 0xab, 0x3c, 0xcd, 0x96, 0x8b, 0x06, 0xf8, 0x66, 0x0a, 0x5a, 0xba, 0x9b,
};
enum { XL_RUNTIME, XL_BOOTCODE };
/* The device takes 34 transmit frames per channel and stalls the endpoint
 * beyond that. The window stays below, so a transmit URB never waits.
 */
#define XL_TX_WINDOW 32
/* Bytes 2-3 of a transmit record come back in its receipt. The high byte is
 * the one the vendor driver sends, the low byte carries the ring slot.
 */
#define XL_TX_TAG 0x0100
/* Channel restarts after a missing or wrong receipt, counted until the next
 * receipt arrives. The channel stays stopped when one more is due.
 */
#define XL_TX_RESTARTS 3
/* Recovery attempts after a device fault. A further fault within the window
 * leaves the device faulted until it is replugged or bound again.
 */
#define XL_RECOVER_ATTEMPTS 3
#define XL_RECOVER_SECONDS 60
struct xl;
#define DIAG_VARIANTS 32
#define DIAG_STATES 256
struct xl_diag_error {
 u8 key[3], first[24], last[24];
 unsigned int count;
};
struct xl_chan {
 struct can_priv can; /* must be first */
 struct xl *xl;
 struct net_device *net;
 unsigned int index;
 spinlock_t txlock; /* transmit ring, between xl_xmit and the worker */
 spinlock_t berr_lock; /* netlink snapshot; never take io from the getter */
 struct can_berr_counter bec;
 bool bec_valid;
 /* Transmit ring: frames handed to the device whose receipt has not
  * arrived, oldest at tx_tail. Both counters run free; the echo skb of a
  * frame sits in the slot counter % XL_TX_WINDOW.
  */
 struct can_frame sent[XL_TX_WINDOW];
 unsigned int tx_head, tx_tail;
 bool tx_open; /* xl_xmit takes frames */
 unsigned long deadline; /* receipt of the oldest open frame */
 struct usb_anchor tx_urbs;
 int tx_status; /* first failed transmit URB, set by its completion */
 bool tx_resync; /* a receipt did not fit: the worker restarts the channel */
 unsigned int tx_restarts; /* channel restarts since the last receipt */
 bool active;
 bool resume; /* ran when the device faulted: the recovery starts it again */
 bool closing; /* serialized with restart and RX by io */
 bool pending_can_error; /* confirmed TX-side CAN error for the oldest open frame */
 bool diagnostic_armed;
 unsigned long diagnostic_deadline;
 unsigned int diagnostic_states, diagnostic_variants, diagnostic_untracked;
 struct xl_diag_error diagnostic_errors[DIAG_VARIANTS];
 u8 diagnostic_last_state[24];
};
struct xl {
 struct usb_device *usb;
 struct usb_interface *intf;
 u32 serial, article, firmware[3];
 u8 license_key[8], license_mask[32];
 bool licenses_valid, oem_valid;
 u8 oem_mask[16];
 u16 piggy[2], transceiver[2], license_updates;
 struct net_device *net[2];
 struct task_struct *thread;
 struct mutex io; /* commands, RX parsing, echo ownership and channel transitions */
 bool dead, fault, ready;
 bool recover; /* fault with a recovery by the worker pending or running */
 bool reset_pending; /* between xl_pre_reset() and xl_post_reset() */
 bool self_reset; /* USB reset by the worker: the reset callbacks stand back */
 unsigned long recover_at; /* earliest time of the next attempt */
 unsigned long recover_since; /* first attempt of the current window */
 unsigned int recover_attempts;
 u8 *cmd, *reply, *rx, *tx; /* heap buffers required for USB DMA */
};
static int drain(struct xl *x);
static void recover_device(struct xl *x);
/* Restrictive fallback: stop the affected channel on its first CAN error. */
static bool isolate_can_errors;
module_param(isolate_can_errors, bool, 0444);
MODULE_PARM_DESC(isolate_can_errors, "Restrictive mode: stop channel on CAN error; false continues verified CAN states");

/* One selected channel only; observation ends three seconds after first TX/error.
 * Read-only module parameter: never a production bus-off implementation. */
static unsigned int diagnose_channel;
module_param(diagnose_channel, uint, 0444);
MODULE_PARM_DESC(diagnose_channel, "Bounded raw CAN error diagnosis: 0=off, 1/2=channel; 3 seconds maximum");

/* Global hardware receive filters, independent of per-socket CAN_RAW filters.
 * Read-only: changing profiles requires unloading the module with channels down.
 * Full bitmap writes avoid relying on unverified partial-update semantics. */
static unsigned int std_filter[2];
module_param_array(std_filter, uint, NULL, 0444);
MODULE_PARM_DESC(std_filter, "Experimental standard RX profiles ch1,ch2: 0=all, 1=0x123, 2=0x120-0x12f");

#ifdef XL_TEST
/* Development builds only (make XL_TEST=1): provokes the faults that
 * tools/recovery_test.py checks the restart and the recovery with. A written
 * code acts once, 21 and 22 until another value is written.
 */
static unsigned int test_fault;
module_param(test_fault, uint, 0644);
MODULE_PARM_DESC(test_fault, "Test build: 11/12 drop the next receipt of channel 1/2, 21/22 drop all receipts, 50 device fault, 51 the same and the recovery without reset fails, 52 the same and every attempt fails, 60 forget the attempts made");
MODULE_INFO(test_build, "fault injection");
static unsigned int test_recovery; /* 50 to 52 while that fault is handled */
static bool test_take(unsigned int code)
{
 if (READ_ONCE(test_fault) != code) return false;
 WRITE_ONCE(test_fault, 0);
 return true;
}
#define test_holds(code) (READ_ONCE(test_fault) == (code))
static int test_device_fault(void)
{
 unsigned int code;
 for (code = 50; code <= 52; code++)
  if (test_take(code)) { test_recovery = code; return -EIO; }
 return 0;
}
#define test_soft_fails() (test_recovery == 51)
#define test_attempt_fails() (test_recovery == 52)
#define test_recovery_done() ((void)(test_recovery = 0))
#else /* no fault injection */
#define test_take(code) false
#define test_holds(code) false
#define test_device_fault() 0
#define test_soft_fails() false
#define test_attempt_fails() false
#define test_recovery_done() ((void)0)
#endif /* XL_TEST */

static void standard_bitmap(u8 *bitmap, unsigned int profile, bool on)
{
 memset(bitmap, 0, 256);
 if (!on) return;
 if (profile == 0) memset(bitmap, 255, 256);
 else if (profile == 1) bitmap[0x24] = 0x08;
 else if (profile == 2) { bitmap[0x24] = 255; bitmap[0x25] = 255; }
}

static bool diagnostic_channel(struct xl_chan *c)
{
 return diagnose_channel == c->index + 1;
}
static void diagnostic_arm(struct xl_chan *c)
{
 if (!diagnostic_channel(c) || c->diagnostic_armed) return;
 c->diagnostic_armed = true;
 c->diagnostic_deadline = jiffies + 3 * HZ;
}

/* Separate state budget; repeating errors cannot consume it.
 * Raw bytes only: no assumptions about firmware controller-state encoding. */
static void diagnostic_record(struct xl_chan *c, const u8 *r)
{
 unsigned int i;
 struct xl_diag_error *entry;
 u8 key[3] = { r[10], r[14], r[15] };
 if (!diagnostic_channel(c) || !c->active) return;
 if (r[0] == 4) {
  memcpy(c->diagnostic_last_state, r, 24);
  if (c->diagnostic_states < DIAG_STATES)
   dev_info(&c->xl->usb->dev, "diagnostic ch%u state-record=%*ph\n", c->index + 1, 24, r);
  c->diagnostic_states++;
  return;
 }
 if (r[0] != 2) return;
 for (i = 0; i < c->diagnostic_variants; i++)
  if (!memcmp(c->diagnostic_errors[i].key, key, sizeof(key))) break;
 if (i == c->diagnostic_variants) {
  if (i == DIAG_VARIANTS) { c->diagnostic_untracked++; return; }
  entry = &c->diagnostic_errors[i];
  memcpy(entry->key, key, sizeof(key));
  memcpy(entry->first, r, 24);
  c->diagnostic_variants++;
 } else entry = &c->diagnostic_errors[i];
 entry->count++;
 memcpy(entry->last, r, 24);
}
static void diagnostic_summary(struct xl_chan *c)
{
 unsigned int i;
 for (i = 0; i < c->diagnostic_variants; i++) {
  struct xl_diag_error *entry = &c->diagnostic_errors[i];
  dev_info(&c->xl->usb->dev, "diagnostic ch%u error-count=%u first-record=%*ph last-record=%*ph\n",
           c->index + 1, entry->count, 24, entry->first, 24, entry->last);
 }
 if (c->diagnostic_states > DIAG_STATES)
  dev_info(&c->xl->usb->dev, "diagnostic ch%u last-state-record=%*ph\n", c->index + 1, 24, c->diagnostic_last_state);
 dev_info(&c->xl->usb->dev, "diagnostic ch%u summary states=%u state-dropped=%u error-untracked=%u\n",
          c->index + 1, c->diagnostic_states,
          c->diagnostic_states > DIAG_STATES ? c->diagnostic_states - DIAG_STATES : 0,
          c->diagnostic_untracked);
}

/* SJA1000 limits. The oscillator runs at 16 MHz, one time quantum is
 * 2 * BRP / 16 MHz, so the CAN core calculates with 8 MHz. */
#define XL_CAN_CLOCK 8000000
static const struct can_bittiming_const xl_bittiming_const = {
 .name = "cancasexl",
 .tseg1_min = 1, .tseg1_max = 16,
 .tseg2_min = 1, .tseg2_max = 8,
 .sjw_max = 4,
 .brp_min = 1, .brp_max = 64, .brp_inc = 1,
};

/* Three results. 0: the firmware accepted the command. -EBADE: the firmware
 * answered this command with a status other than 0; the reply stays in
 * x->reply and the device is not faulted. Any other negative value: USB or
 * protocol error, the device is faulted.
 */
static int command(struct xl *x, unsigned int len, unsigned int expected)
{
 int ret, actual = 0;
 const char *phase = "write";
 u16 op = get_unaligned_le16(x->cmd);
 if (x->dead || x->fault)
  return -ENODEV;
 ret = usb_bulk_msg(x->usb, usb_sndbulkpipe(x->usb, 1), x->cmd, len, &actual, 2000);
 if (!ret && actual != len) ret = -EIO;
 if (!ret) {
  phase = "reply";
  actual = 0;
  ret = usb_bulk_msg(x->usb, usb_rcvbulkpipe(x->usb, 1), x->reply, 512, &actual, 2000);
  if (!ret && actual >= 4 && get_unaligned_le16(x->reply) == (op | 0x80) &&
      get_unaligned_le16(x->reply + 2)) {
   dev_warn(&x->usb->dev, "command op=0x%02x field=%u refused by the firmware: %*ph\n",
            op, len >= 4 ? get_unaligned_le16(x->cmd + 2) : 0, min(actual, 16), x->reply);
   return -EBADE;
  }
  if (!ret && (actual != expected || get_unaligned_le16(x->reply) != (op | 0x80))) ret = -EPROTO;
 }
 if (ret) {
  dev_err(&x->usb->dev,
          "command op=0x%02x field=%u phase=%s error=%d actual=%d expected=%u\n",
          op, len >= 4 ? get_unaligned_le16(x->cmd + 2) : 0,
          phase, ret, actual, phase[0] == 'w' ? len : expected);
  if (phase[0] == 'r' && actual > 0)
   dev_err(&x->usb->dev, "command reply: %*ph\n", min(actual, 32), x->reply);
  x->fault = true; /* never retry a possibly consumed command */
 }
 return ret;
}
static void setup_cmd(struct xl *x, u16 op, u16 ch)
{
 memset(x->cmd, 0, 512);
 put_unaligned_le16(op, x->cmd);
 put_unaligned_le16(ch, x->cmd + 2);
}
static int simple(struct xl *x, u16 op, u16 ch, unsigned int len)
{
 setup_cmd(x, op, ch);
 return command(x, len, 6);
}
static int filter(struct xl *x, unsigned int ch, bool on)
{
 setup_cmd(x, 0x22, ch);
 x->cmd[4] = 1; x->cmd[9] = 1;
 standard_bitmap(x->cmd + 10, std_filter[ch], on);
 return command(x, 267, 6);
}
/* Frames handed to the device whose receipt has not arrived. */
static unsigned int tx_open_frames(struct xl_chan *c)
{
 unsigned int n;
 spin_lock_bh(&c->txlock);
 n = c->tx_head - c->tx_tail;
 spin_unlock_bh(&c->txlock);
 return n;
}
/* io held. The channel runs: xl_xmit takes frames, the ring starts empty. */
static void open_tx(struct xl_chan *c)
{
 spin_lock_bh(&c->txlock);
 c->tx_head = 0; c->tx_tail = 0;
 WRITE_ONCE(c->tx_status, 0);
 c->tx_open = true;
 spin_unlock_bh(&c->txlock);
}
/* io held. xl_xmit takes no more frames. Transmit URBs that have not
 * completed are taken back, so that nothing follows on the endpoint.
 */
static void block_tx(struct xl_chan *c)
{
 spin_lock_bh(&c->txlock);
 c->tx_open = false;
 spin_unlock_bh(&c->txlock);
 usb_kill_anchored_urbs(&c->tx_urbs);
}
/* io held. The channel stop leaves the transmit frames queued in the device:
 * of N frames without receipt all but one went onto the bus at the next
 * channel start. A record with tag 0x0e on the transmit endpoint empties the
 * queue, also a full one. The vendor driver writes it at this place of its
 * channel stop. The device answers with a record of the same tag on the event
 * endpoint; record() passes over it.
 */
static int flush_tx(struct xl *x, unsigned int ch)
{
 int ret, actual = 0;
 if (x->dead || x->fault)
  return -ENODEV;
 memset(x->tx, 0, 24); x->tx[0] = 0x0e; x->tx[1] = ch;
 ret = usb_bulk_msg(x->usb, usb_sndbulkpipe(x->usb, 3 + ch), x->tx, 24, &actual, 2000);
 if (!ret && actual != 24) ret = -EIO;
 if (ret)
  dev_err(&x->usb->dev, "transmit queue flush failed: channel=%u endpoint=0x%02x status=%d actual=%d expected=24\n",
          ch + 1, 3 + ch, ret, actual);
 return ret;
}
/* io held. flush: the channel was started. A channel whose start the
 * firmware refused has taken no frame.
 */
static int stop_channel(struct xl_chan *c, bool flush)
{
 struct xl *x = c->xl;
 int ret;
 block_tx(c);
 setup_cmd(x, 0x20, c->index);
 put_unaligned_le32(9, x->cmd + 4);
 ret = command(x, 8, 6);
 if (!ret) ret = simple(x, 0x19, c->index, 4);
 if (!ret && flush) ret = flush_tx(x, c->index);
 if (!ret) ret = filter(x, c->index, false);
 return ret;
}
/* Opcode 0x1d: bit rate, TSEG1, TSEG2, SJW, number of samples. The firmware
 * derives the prescaler from the bit rate and the segment sum.
 * Opcode 0x1c: output mode, 1 = normal, 2 = transmitter off: no acknowledge
 * and no transmission. The firmware refuses 0 and 3.
 */
static int start_hw(struct xl_chan *c)
{
 struct xl *x = c->xl;
 const struct can_bittiming *bt = &c->can.bittiming;
 int ret = simple(x, 0x23, c->index, 12);
 if (ret) return ret;
 ret = filter(x, c->index, true);
 if (ret) return ret;
 setup_cmd(x, 0x1d, c->index);
 put_unaligned_le32(bt->bitrate, x->cmd + 4);
 put_unaligned_le32(bt->prop_seg + bt->phase_seg1, x->cmd + 8);
 put_unaligned_le32(bt->phase_seg2, x->cmd + 12);
 put_unaligned_le32(bt->sjw, x->cmd + 16);
 put_unaligned_le32(1, x->cmd + 20);
 ret = command(x, 24, 6);
 if (ret) return ret;
 setup_cmd(x, 0x1c, c->index);
 put_unaligned_le32(c->can.ctrlmode & CAN_CTRLMODE_LISTENONLY ? 2 : 1, x->cmd + 4);
 ret = command(x, 8, 6);
 if (ret) return ret;
 return simple(x, 0x18, c->index, 4);
}
static int stop_hw(struct xl_chan *c)
{
 return stop_channel(c, true);
}
/* io held. Ends every open frame without a receipt: the echo ring is emptied
 * and the frames count as dropped. The queue in the device is emptied by
 * stop_hw().
 */
static void cancel_tx(struct xl_chan *c)
{
 unsigned int n;
 block_tx(c);
 spin_lock_bh(&c->txlock);
 n = c->tx_head - c->tx_tail;
 for (; c->tx_tail != c->tx_head; c->tx_tail++)
  can_free_echo_skb(c->net, c->tx_tail % XL_TX_WINDOW, NULL);
 c->tx_head = 0; c->tx_tail = 0;
 WRITE_ONCE(c->tx_status, 0);
 spin_unlock_bh(&c->txlock);
 c->net->stats.tx_dropped += n;
}
/* io held. The device takes no further command and both interfaces are
 * detached; sockets and settings stay. The worker brings the device back
 * (recover_device) and starts the channels that ran. With the attempts used
 * up the state stays as it is left here.
 */
static void fault_device(struct xl *x, int err)
{
 unsigned int i;
 x->fault = true;
 for (i = 0; i < 2; i++) {
  struct xl_chan *c = netdev_priv(x->net[i]);
  if (c->active && !c->closing) c->resume = true;
  netif_device_detach(c->net);
  netif_carrier_off(c->net);
  cancel_tx(c);
  c->active = false;
  c->tx_resync = false;
  c->pending_can_error = false;
  /* A bus-off channel keeps its state: its restart is still due. */
  if (c->can.state != CAN_STATE_BUS_OFF) c->can.state = CAN_STATE_STOPPED;
 }
 if (x->recover) return; /* raised by a recovery attempt: the worker goes on */
 x->recover = true;
 x->recover_at = jiffies + msecs_to_jiffies(250);
 dev_err(&x->usb->dev, "transport/protocol fault %d (not classified as bus-off); recovery follows\n", err);
}
/* io held. The firmware refused a setting of the channel start: the device
 * stays usable. The channel goes back to its stopped state; only a USB error
 * on that way faults the device.
 */
static int start_refused(struct xl_chan *c)
{
 int ret = stop_channel(c, false);
 if (ret && ret != -EBADE) fault_device(c->xl, ret);
 return -EINVAL;
}
/* A channel-local CAN/status/TX-receipt problem is not a USB failure.
 * Only a failed stop command escalates to the device-wide transport handler.
 */
static int halt_channel(struct xl_chan *c, const char *reason)
{
 int ret;
 netif_tx_disable(c->net);
 netif_carrier_off(c->net);
 ret = stop_hw(c);
 if (ret) return ret;
 c->active = false;
 cancel_tx(c);
 c->pending_can_error = false;
 c->can.state = CAN_STATE_STOPPED;
 dev_warn(&c->xl->usb->dev, "channel %u stopped: %s; down/up required\n",
          c->index + 1, reason);
 return 0;
}

/* Called by worker with io held, independently of further RX records. */
static int diagnostic_tick(struct xl_chan *c)
{
 int ret;
 if (!c->diagnostic_armed || !time_after_eq(jiffies, c->diagnostic_deadline)) return 0;
 netif_tx_disable(c->net);
 netif_carrier_off(c->net);
 ret = stop_hw(c);
 diagnostic_summary(c);
 if (ret) return ret; /* global transport fault handled by worker */
 c->active = false;
 cancel_tx(c);
 c->can.state = CAN_STATE_STOPPED;
 dev_info(&c->xl->usb->dev, "diagnostic ch%u window ended; stopped (not classified as bus-off)\n", c->index + 1);
 return 0;
}

/* io held, worker only: drain() reads the event endpoint. The receipt of the
 * oldest open frame is missing or does not fit its frame. The channel is
 * stopped, the open frames end as dropped, events on their way are read and
 * the channel starts again with its settings. Sockets stay as they are and
 * get an error frame. After XL_TX_RESTARTS restarts without a receipt in
 * between the channel stays stopped.
 */
static int restart_channel(struct xl_chan *c, const char *reason, bool timeout)
{
 struct xl *x = c->xl;
 struct can_frame *cf;
 struct sk_buff *skb;
 unsigned long flags;
 int ret;
 c->tx_resync = false;
 if (c->tx_restarts >= XL_TX_RESTARTS) return halt_channel(c, reason);
 netif_tx_disable(c->net);
 ret = stop_hw(c);
 if (ret) return ret;
 c->active = false;
 cancel_tx(c);
 c->pending_can_error = false;
 c->diagnostic_armed = false;
 ret = drain(x);
 if (!ret) ret = start_hw(c);
 if (ret == -EBADE) {
  start_refused(c);
  if (x->fault) return -EIO;
  netif_carrier_off(c->net);
  c->can.state = CAN_STATE_STOPPED;
  dev_warn(&x->usb->dev, "channel %u stopped: %s, restart refused; down/up required\n",
           c->index + 1, reason);
  return 0;
 }
 if (ret) {
  /* Device fault: the recovery starts the channel. */
  c->resume = true;
  return ret;
 }
 spin_lock_irqsave(&c->berr_lock, flags);
 c->bec_valid = false;
 spin_unlock_irqrestore(&c->berr_lock, flags);
 c->tx_restarts++;
 c->can.can_stats.restarts++;
 c->active = true;
 c->can.state = CAN_STATE_ERROR_ACTIVE;
 open_tx(c);
 skb = alloc_can_err_skb(c->net, &cf);
 if (skb) {
  cf->can_id |= CAN_ERR_RESTARTED;
  if (timeout) cf->can_id |= CAN_ERR_TX_TIMEOUT;
  c->net->stats.rx_packets++; c->net->stats.rx_bytes += CAN_ERR_DLC;
  netif_rx(skb);
 } else c->net->stats.rx_dropped++;
 netif_wake_queue(c->net);
 dev_warn(&x->usb->dev, "channel %u restarted: %s (restart %u of %u without a receipt)\n",
          c->index + 1, reason, c->tx_restarts, XL_TX_RESTARTS);
 return 0;
}

/* Firmware 8.7.16: Windows ASC/USB comparison, 4204 errors, 31 explicit
 * counter pairs and warning/passive status transitions. Tag 2: state/TX/RX
 * at 10/11/12; tag 4: at 11/12/13. Bus-off status 1 verified
 * against a Windows short-circuit capture; its counter bytes are not valid.
 */
static int decode_status(const u8 *r, enum can_state *state, u8 *tx, u8 *rx)
{
 unsigned int off = r[0] == 2 ? 10 : 11;
 switch (r[off]) {
 case 8: *state = CAN_STATE_ERROR_ACTIVE; break;
 case 4: *state = CAN_STATE_ERROR_WARNING; break;
 case 2: *state = CAN_STATE_ERROR_PASSIVE; break;
 case 1: *state = CAN_STATE_BUS_OFF; break;
 default: return -EPROTO; /* stop conservatively; do not guess bus-off */
 }
 *tx = r[off + 1]; *rx = r[off + 2];
 return 0;
}
static void apply_status(struct xl_chan *c, enum can_state state, u8 tx, u8 rx,
                         struct can_frame *cf)
{
 enum can_state tx_state = CAN_STATE_ERROR_ACTIVE, rx_state = CAN_STATE_ERROR_ACTIVE;
 unsigned long flags;
 spin_lock_irqsave(&c->berr_lock, flags);
 c->bec.txerr = tx; c->bec.rxerr = rx; c->bec_valid = true;
 spin_unlock_irqrestore(&c->berr_lock, flags);
 if (cf) {
  cf->can_id |= CAN_ERR_CNT;
  cf->data[6] = tx; cf->data[7] = rx;
 }
 /* Raw status determines overall state. Attribute its direction to the
  * larger counter, as in other SocketCAN USB drivers; equal means both. */
 if (tx >= rx) tx_state = state;
 if (rx >= tx) rx_state = state;
 if (state != c->can.state)
  can_change_state(c->net, cf, tx_state, rx_state);
}
static int xl_get_berr_counter(const struct net_device *net, struct can_berr_counter *bec)
{
 struct xl_chan *c = netdev_priv(net);
 unsigned long flags;
 int ret;
 spin_lock_irqsave(&c->berr_lock, flags);
 ret = c->bec_valid ? 0 : -EOPNOTSUPP;
 if (!ret) *bec = c->bec;
 spin_unlock_irqrestore(&c->berr_lock, flags);
 return ret;
}
/* io held. Stop hardware before publishing bus-off to prevent unsolicited
 * recovery and settle pending TX ownership before CAN core restart work runs.
 * Do not publish the firmware's bus-off counter sentinel as a real counter.
 */
static int enter_bus_off(struct xl_chan *c)
{
 struct can_frame *cf = NULL;
 struct sk_buff *skb;
 unsigned long flags;
 int ret;
 if (c->can.state == CAN_STATE_BUS_OFF || !c->active || c->closing) return 0;
 netif_tx_disable(c->net);
 netif_carrier_off(c->net);
 ret = stop_hw(c);
 if (ret) return ret;
 c->active = false;
 c->diagnostic_armed = false;
 cancel_tx(c);
 c->pending_can_error = false;
 spin_lock_irqsave(&c->berr_lock, flags);
 c->bec_valid = false;
 spin_unlock_irqrestore(&c->berr_lock, flags);
 skb = alloc_can_err_skb(c->net, &cf);
 if (!skb) { cf = NULL; c->net->stats.rx_dropped++; }
 can_change_state(c->net, cf, CAN_STATE_BUS_OFF, CAN_STATE_ERROR_ACTIVE);
 if (skb) {
  c->net->stats.rx_packets++; c->net->stats.rx_bytes += CAN_ERR_DLC;
  netif_rx(skb);
 }
 /* CAN core owns restart-ms timing and manual restart semantics. */
 can_bus_off(c->net);
 return 0;
}

static int controller_status(struct xl_chan *c, const u8 *r)
{
 struct can_frame *cf = NULL;
 struct sk_buff *skb = NULL;
 enum can_state state;
 u8 tx, rx;
 int ret;
 if (!c->active || c->closing) return 0;
 ret = decode_status(r, &state, &tx, &rx);
 if (ret) {
  dev_err(&c->xl->usb->dev, "unverified controller status: %*ph\n", 24, r);
  return halt_channel(c, "unverified controller status (not classified as bus-off)");
 }
 if (state == CAN_STATE_BUS_OFF) return enter_bus_off(c);
 if (state != c->can.state) {
  skb = alloc_can_err_skb(c->net, &cf);
  if (!skb) { cf = NULL; c->net->stats.rx_dropped++; }
 }
 apply_status(c, state, tx, rx, cf);
 if (skb) {
  c->net->stats.rx_packets++; c->net->stats.rx_bytes += CAN_ERR_DLC;
  netif_rx(skb);
 }
 return 0;
}

/* Called with io held. ECC and state/counters verified against CANalyzer. */
static int can_error(struct xl_chan *c, const u8 *r)
{
 struct can_frame *cf = NULL;
 struct sk_buff *skb;
 enum can_state state;
 u8 tx, rx, ecc = r[14];
 int ret;
 if (!c->active || c->closing) return 0; /* late records after a confirmed stop */
 ret = decode_status(r, &state, &tx, &rx);
 if (ret) {
  dev_err(&c->xl->usb->dev, "unverified error status: %*ph\n", 24, r);
  return halt_channel(c, "unverified CAN error status (not classified as bus-off)");
 }
 if (state == CAN_STATE_BUS_OFF) return enter_bus_off(c);
 c->can.can_stats.bus_error++;
 if (ecc & 0x20) c->net->stats.rx_errors++;
 else c->net->stats.tx_errors++;
 skb = alloc_can_err_skb(c->net, &cf);
 if (!skb) cf = NULL;
 apply_status(c, state, tx, rx, cf);
 if (skb) {
  cf->can_id |= CAN_ERR_PROT | CAN_ERR_BUSERROR;
  if (!(ecc & 0x20)) cf->data[2] |= CAN_ERR_PROT_TX;
  switch (ecc >> 6) {
  case 0: cf->data[2] |= CAN_ERR_PROT_BIT; break;
  case 1: cf->data[2] |= CAN_ERR_PROT_FORM; break;
  case 2: cf->data[2] |= CAN_ERR_PROT_STUFF; break;
  }
  /* SJA1000 ECC segment values match SocketCAN CAN_ERR_PROT_LOC_*.
   * Unknown positions remain unspecified instead of publishing raw status.
   */
  switch (ecc & 0x1f) {
  case 0x03: case 0x02: case 0x06: case 0x04: case 0x05:
  case 0x07: case 0x0f: case 0x0e: case 0x0c: case 0x0d:
  case 0x09: case 0x0b: case 0x0a: case 0x08: case 0x18:
  case 0x19: case 0x1b: case 0x1a: case 0x12:
   cf->data[3] = ecc & 0x1f; break;
  }
  if (ecc == 0xd9) cf->can_id |= CAN_ERR_ACK;
  c->net->stats.rx_packets++; c->net->stats.rx_bytes += CAN_ERR_DLC;
  netif_rx(skb);
 } else c->net->stats.rx_dropped++;
 dev_warn_ratelimited(&c->xl->usb->dev,
          "channel %u CAN error: ECC=%02x raw10-15=%*ph; isolate=%u\n",
          c->index + 1, ecc, 6, r + 10, isolate_can_errors);
 if (diagnostic_channel(c)) { diagnostic_arm(c); return 0; }
 if (!isolate_can_errors) {
  /* Do not discard a frame which the controller can still retransmit.
   * Keep the open frames and backpressure until receipt or explicit down/up.
   * RX-side errors do not explain a missing TX receipt.
   */
  if (!(ecc & 0x20) && tx_open_frames(c)) c->pending_can_error = true;
  return 0;
 }
 return halt_channel(c, "restrictive CAN error policy");
}
/* Firmware event bytes 4..9: unsigned 48-bit little-endian 16 MHz clock.
 * Return raw device time, NOT host wall time. Both channels share this domain.
 * No host anchor, per-channel offset or monotonic clamping: resets and the
 * approximately 203.6-day wrap remain observable. Integer ns truncate 0.5 ns.
 * The maximum 48-bit value times 125 fits comfortably in u64 and ktime_t.
 */
static u64 xl_timestamp_ns(const u8 *r)
{
 u64 ticks = (u64)get_unaligned_le32(r + 4) |
             ((u64)get_unaligned_le16(r + 8) << 32);
 return (ticks * 125) >> 1;
}

/* Bit 7 of the channel byte: the device lost events before this record. The
 * record itself is complete and is handled like any other. A lost receipt
 * shows at the next receipt or at the receipt deadline; the channel is
 * restarted there.
 */
static void rx_overrun(struct xl_chan *c)
{
 struct can_frame *cf;
 struct sk_buff *skb;
 c->net->stats.rx_over_errors++;
 c->net->stats.rx_errors++;
 dev_warn_ratelimited(&c->xl->usb->dev, "channel %u: overrun flag, the device lost events\n", c->index + 1);
 if (!c->active || c->closing) return;
 skb = alloc_can_err_skb(c->net, &cf);
 if (!skb) { c->net->stats.rx_dropped++; return; }
 cf->can_id |= CAN_ERR_CRTL;
 cf->data[1] = CAN_ERR_CRTL_RX_OVERFLOW;
 c->net->stats.rx_packets++; c->net->stats.rx_bytes += CAN_ERR_DLC;
 netif_rx(skb);
}

static int record(struct xl *x, const u8 *r)
{
 struct xl_chan *c;
 struct can_frame *cf;
 struct sk_buff *skb;
 canid_t id;
 u8 len;
 unsigned int ch = r[1] & 0x7f;
 if (ch > 1) {
  dev_err(&x->usb->dev, "RX record rejected: invalid channel=%u tag=0x%02x\n", ch, r[0]);
  return -EPROTO;
 }
 c = netdev_priv(x->net[ch]);
 if (r[1] & 0x80) rx_overrun(c);
 diagnostic_record(c, r);
 if (r[0] == 2) return can_error(c, r);
 if (r[0] == 4) return controller_status(c, r);
 if (r[0] != 1) return 0;
 if (r[14] > CAN_MAX_RAW_DLC || (r[15] & ~0x05)) {
  dev_err(&x->usb->dev, "RX record rejected: channel=%u dlc=%u flags=0x%02x\n",
          ch + 1, r[14], r[15]);
  return -EPROTO;
 }
 len = can_cc_dlc2len(r[14]);
 id = get_unaligned_le32(r + 10);
 if ((id & ~CAN_EFF_FLAG) > ((id & CAN_EFF_FLAG) ? CAN_EFF_MASK : CAN_SFF_MASK)) {
  dev_err(&x->usb->dev, "RX record rejected: channel=%u invalid CAN ID=0x%08x\n", ch + 1, id);
  return -EPROTO;
 }
 if (r[15] & 0x04) id |= CAN_RTR_FLAG;
 if (!c->active || c->closing) return 0;
 if (r[15] & 0x01) {
  /* Receipts arrive in the order of transmission: this one belongs to the
   * oldest open frame and carries the tag of its slot.
   */
  unsigned int slot, open;
  struct can_frame sent;
  /* After a receipt that did not fit, the following ones belong to a ring
   * the worker is about to drop.
   */
  if (c->tx_resync || test_take(11 + ch) || test_holds(21 + ch)) return 0;
  spin_lock_bh(&c->txlock);
  open = c->tx_head - c->tx_tail;
  slot = c->tx_tail % XL_TX_WINDOW;
  sent = c->sent[slot];
  if (!open || get_unaligned_le16(r + 2) != (XL_TX_TAG | slot) || sent.can_id != id ||
      can_get_cc_dlc(&sent, c->can.ctrlmode) != r[14] ||
      (!(id & CAN_RTR_FLAG) && memcmp(sent.data, r + 16, len))) {
   spin_unlock_bh(&c->txlock);
   dev_err(&x->usb->dev,
           "TX receipt rejected: channel=%u open=%u expected_tag=0x%04x received_tag=0x%04x expected_id=0x%08x received_id=0x%08x expected_dlc=%u received_dlc=%u data_match=%u\n",
           ch + 1, open, XL_TX_TAG | slot, get_unaligned_le16(r + 2), sent.can_id, id,
           can_get_cc_dlc(&sent, c->can.ctrlmode), r[14],
           !!((id & CAN_RTR_FLAG) || !memcmp(sent.data, r + 16, len)));
   /* The worker restarts the channel after this transfer. */
   c->tx_resync = true;
   return 0;
  }
  /* The CAN echo helper delivers requested TX timestamps to MSG_ERRQUEUE.
   * Set the stamp before it consumes the echo skb.
   */
  skb = c->can.echo_skb[slot];
  if (skb) skb_hwtstamps(skb)->hwtstamp = ns_to_ktime(xl_timestamp_ns(r));
  c->net->stats.tx_bytes += can_get_echo_skb(c->net, slot, NULL);
  c->net->stats.tx_packets++;
  c->tx_tail++;
  c->deadline = jiffies + 5 * HZ;
  netif_wake_queue(c->net);
  spin_unlock_bh(&c->txlock);
  c->pending_can_error = false;
  c->tx_restarts = 0;
 } else {
  skb = alloc_can_skb(c->net, &cf);
  if (!skb) { c->net->stats.rx_dropped++; return 0; }
  skb_hwtstamps(skb)->hwtstamp = ns_to_ktime(xl_timestamp_ns(r));
  cf->can_id = id;
  can_frame_set_cc_len(cf, r[14], c->can.ctrlmode);
  if (!(id & CAN_RTR_FLAG)) memcpy(cf->data, r + 16, cf->len);
  c->net->stats.rx_packets++;
  c->net->stats.rx_bytes += (id & CAN_RTR_FLAG) ? 0 : cf->len;
  netif_rx(skb);
 }
 return 0;
}
/* Validate entire transfer layout before processing any of its records. */
static int rx_layout_fault(struct xl *x, unsigned int len, unsigned int off,
                           const char *reason)
{
 dev_err(&x->usb->dev, "RX layout rejected: endpoint=0x82 actual=%u offset=%u reason=%s\n",
         len, off, reason);
 return -EPROTO;
}
static int parse_rx(struct xl *x, unsigned int len)
{
 unsigned int off, n, size, i;
 int ret;
 for (i = 0; i < 2; i++) {
  off = 0;
  while (off < len) {
   if (len - off < 4) return rx_layout_fault(x, len, off, "truncated count");
   n = get_unaligned_le32(x->rx + off);
   if (n > (len - off - 4) / 24) return rx_layout_fault(x, len, off, "count exceeds transfer");
   size = 4 + n * 24;
   if (off == 0 && size == len) { /* compact transfer */ }
   else if (n == 21 && len - off >= 512) {
    if (get_unaligned_le32(x->rx + off + 508)) return rx_layout_fault(x, len, off, "nonzero padding");
    size = 512;
   } else if (n > 21 || size != len - off) return rx_layout_fault(x, len, off, "invalid block size");
   if (i) for (unsigned int j = 0; j < n; j++) {
    ret = record(x, x->rx + off + 4 + j * 24);
    if (ret) {
     dev_err(&x->usb->dev, "RX record failed: endpoint=0x82 actual=%u offset=%u tag=0x%02x error=%d\n",
             len, off + 4 + j * 24, x->rx[off + 4 + j * 24], ret);
     return ret;
    }
   }
   off += size;
  }
 }
 return len >= 4 ? 0 : rx_layout_fault(x, len, 0, "missing count");
}
static int receive(struct xl *x, unsigned int timeout)
{
 int actual = 0, ret, status;
 ret = usb_bulk_msg(x->usb, usb_rcvbulkpipe(x->usb, 2), x->rx, RX_SIZE, &actual, timeout);
 if (ret && ret != -ETIMEDOUT) {
  dev_err(&x->usb->dev, "USB RX failed: endpoint=0x82 status=%d actual=%d requested=%u timeout_ms=%u\n",
          ret, actual, RX_SIZE, timeout);
  return ret;
 }
 status = ret;
 if (actual) {
  ret = parse_rx(x, actual);
  if (ret) {
   dev_err(&x->usb->dev, "RX parsing failed: endpoint=0x82 usb_status=%d actual=%d error=%d\n",
           status, actual, ret);
   return ret;
  }
  /* A valid count=0 packet means no events, not drain progress. */
  return actual == 4 && !get_unaligned_le32(x->rx) ? 0 : 1;
 }
 if (ret == -ETIMEDOUT) return 0;
 dev_err(&x->usb->dev, "USB RX rejected: endpoint=0x82 status=0 actual=0 reason=empty successful transfer\n");
 return -EPROTO;
}
static int drain(struct xl *x)
{
 unsigned long until = jiffies + msecs_to_jiffies(500);
 unsigned int transfers = 0;
 int ret;
 do {
  ret = receive(x, 1);
  if (ret <= 0) {
   if (ret) dev_err(&x->usb->dev, "drain receive failed: %d after %u transfers\n", ret, transfers);
   return ret;
  }
  transfers++;
  /* Both channels share this endpoint. An active peer may produce events
   * indefinitely, especially ACK errors while this channel is stopped.
   * Process (never discard) a bounded batch, then let the channel transition
   * proceed. The worker resumes parsing the remaining stream under io.
   * With no active channel, retain the strict idle/deadline check.
   */
  if (transfers >= 16 &&
      (((struct xl_chan *)netdev_priv(x->net[0]))->active ||
       ((struct xl_chan *)netdev_priv(x->net[1]))->active))
   return 0;
 } while (time_before(jiffies, until));
 dev_err(&x->usb->dev, "drain deadline exceeded: %u transfers, last count=%u\n",
         transfers, get_unaligned_le32(x->rx));
 return -ETIMEDOUT;
}
static int worker(void *arg)
{
 struct xl *x = arg;
 while (!kthread_should_stop()) {
  unsigned int i;
  int ret = 0;
  bool idle = false, tx_busy = false;
  mutex_lock(&x->io);
  if (x->dead || (x->fault && !x->recover)) {
   mutex_unlock(&x->io);
   /* Stay alive until kthread_stop(): xl_disconnect() always stops this
    * thread, and stopping a kthread that already returned is a
    * use-after-free (NULL dereference in kthread_stop after a transport
    * fault followed by unplug). */
   set_current_state(TASK_INTERRUPTIBLE);
   if (!kthread_should_stop())
    schedule();
   __set_current_state(TASK_RUNNING);
   continue;
  }
  if (!x->ready) { mutex_unlock(&x->io); msleep(10); continue; }
  if (x->fault) {
   /* fault_device() left the recovery to this thread. */
   bool due = !x->reset_pending && time_after_eq(jiffies, x->recover_at);
   if (due) recover_device(x);
   mutex_unlock(&x->io);
   if (!due) msleep(20);
   continue;
  }
  if (test_take(60)) x->recover_attempts = 0;
  ret = test_device_fault();
  for (i = 0; i < 2 && !ret; i++) {
   struct xl_chan *c = netdev_priv(x->net[i]);
   bool open, late;
   if (!c->active || c->closing) continue;
   ret = diagnostic_tick(c);
   if (ret || !c->active) continue;
   /* xl_xmit hands the frames to the device. Here: a transmit URB that
    * failed and the receipt of the oldest open frame.
    */
   ret = READ_ONCE(c->tx_status);
   if (ret) {
    dev_err(&x->usb->dev, "USB TX failed: channel=%u endpoint=0x%02x status=%d\n", i + 1, 3 + i, ret);
    continue;
   }
   spin_lock_bh(&c->txlock);
   open = c->tx_head != c->tx_tail;
   late = open && time_after_eq(jiffies, c->deadline);
   spin_unlock_bh(&c->txlock);
   if (!open) continue;
   diagnostic_arm(c);
   if (late && (isolate_can_errors || !c->pending_can_error))
    ret = restart_channel(c, "TX receipt timeout", true);
  }
  if (!ret) { ret = receive(x, 1); idle = ret == 0; if (ret > 0) ret = 0; }
  /* A receipt that did not fit its frame: record() left the restart to here. */
  for (i = 0; i < 2 && !ret; i++) {
   struct xl_chan *c = netdev_priv(x->net[i]);
   if (!c->tx_resync) continue;
   if (c->active && !c->closing) ret = restart_channel(c, "TX receipt rejected", false);
   else c->tx_resync = false;
  }
  if (ret) fault_device(x, ret);
  /* count=0 does not imply an idle device: receipts can still be on their
   * way. Keep polling while a channel has open frames that the controller
   * still tries to send; sleep when there is no TX work (including RX-only).
   */
  if (!ret) {
   for (i = 0; i < 2; i++) {
    struct xl_chan *c = netdev_priv(x->net[i]);
    if (!c->active || c->closing || c->pending_can_error) continue;
    tx_busy |= tx_open_frames(c) != 0;
   }
  }
  mutex_unlock(&x->io);
  if (idle && !tx_busy) usleep_range(500, 1000);
  else cond_resched();
 }
 return 0;
}
static int xl_open(struct net_device *net)
{
 struct xl_chan *c = netdev_priv(net);
 struct xl *x = c->xl;
 int ret = open_candev(net);
 if (ret) return ret;
 mutex_lock(&x->io);
 if (x->dead || x->fault) ret = -ENODEV;
 else {
  dev_info(&x->usb->dev, "channel %u open: draining RX\n", c->index + 1);
  ret = drain(x);
  if (!ret) {
   dev_info(&x->usb->dev, "channel %u open: configuring %u bit/s\n",
            c->index + 1, c->can.bittiming.bitrate);
   ret = start_hw(c);
  }
  if (ret == -EBADE) ret = start_refused(c);
  else if (ret) fault_device(x, ret);
 }
 if (!ret) {
  c->closing = false;
  spin_lock_irq(&c->berr_lock);
  c->bec_valid = false;
  spin_unlock_irq(&c->berr_lock);
  c->diagnostic_armed = false;
  c->diagnostic_states = 0; c->diagnostic_variants = 0; c->diagnostic_untracked = 0;
  memset(c->diagnostic_errors, 0, sizeof(c->diagnostic_errors));
  if (diagnostic_channel(c))
   dev_info(&x->usb->dev, "diagnostic ch%u begin\n", c->index + 1);
  c->pending_can_error = false;
  c->tx_resync = false; c->tx_restarts = 0;
  c->active = true; c->can.state = CAN_STATE_ERROR_ACTIVE;
  open_tx(c);
  netif_carrier_on(net); netif_start_queue(net);
 }
 mutex_unlock(&x->io);
 if (ret) close_candev(net);
 return ret;
}
/* Called by CAN core for both manual and delayed bus-off restart.
 * Never cancel restart_work here: this callback may be that work itself.
 */
static int xl_set_mode(struct net_device *net, enum can_mode mode)
{
 struct xl_chan *c = netdev_priv(net);
 struct xl *x = c->xl;
 int ret;
 if (mode != CAN_MODE_START) return -EOPNOTSUPP;
 mutex_lock(&x->io);
 if (x->dead || x->fault) { ret = -ENODEV; goto out; }
 if (c->closing || !netif_running(net) || c->can.state != CAN_STATE_BUS_OFF) {
  ret = -EBUSY; goto out;
 }
 /* enter_bus_off already confirmed stop and released the echo slot. */
 ret = drain(x);
 if (!ret) ret = start_hw(c);
 if (ret == -EBADE) { ret = start_refused(c); goto out; }
 if (ret) { fault_device(x, ret); goto out; }
 spin_lock_irq(&c->berr_lock);
 c->bec_valid = false;
 spin_unlock_irq(&c->berr_lock);
 c->pending_can_error = false;
 c->diagnostic_armed = false;
 c->tx_resync = false; c->tx_restarts = 0;
 c->active = true;
 c->can.state = CAN_STATE_ERROR_ACTIVE;
 open_tx(c);
 netif_wake_queue(net);
 dev_info(&x->usb->dev, "channel %u restarted after bus-off\n", c->index + 1);
out:
 mutex_unlock(&x->io);
 return ret;
}

static int xl_stop(struct net_device *net)
{
 struct xl_chan *c = netdev_priv(net);
 struct xl *x = c->xl;
 int ret = 0;
 /* Block new restart/notification work before waiting, without holding io. */
 mutex_lock(&x->io);
 c->closing = true;
 mutex_unlock(&x->io);
 cancel_delayed_work_sync(&c->can.restart_work);
 netif_tx_disable(net);
 mutex_lock(&x->io);
 if (!x->dead && !x->fault && c->active) ret = stop_hw(c);
 c->active = false;
 c->resume = false;
 cancel_tx(c);
 if (!ret && !x->dead && !x->fault) ret = drain(x);
 if (ret) fault_device(x, ret);
 c->can.state = CAN_STATE_STOPPED;
 netif_carrier_off(net);
 mutex_unlock(&x->io);
 close_candev(net);
 return 0;
}
/* Completion of a transmit URB. The ring belongs to xl_xmit and the worker:
 * a failure is only noted here, the worker acts on it.
 */
static void xl_tx_done(struct urb *urb)
{
 struct xl_chan *c = urb->context;
 switch (urb->status) {
 case 0:
 case -ENOENT: case -ECONNRESET: case -ESHUTDOWN: /* taken back by block_tx() */
  return;
 }
 if (!READ_ONCE(c->tx_status)) WRITE_ONCE(c->tx_status, urb->status);
}
/* Hands the frame to the device at once. Up to XL_TX_WINDOW frames are on
 * their way; the queue stops at that number and continues with a receipt.
 * The echo skb is in its slot before the URB leaves, the receipt cannot
 * arrive earlier.
 */
static netdev_tx_t xl_xmit(struct sk_buff *skb, struct net_device *net)
{
 struct xl_chan *c = netdev_priv(net);
 struct xl *x = c->xl;
 struct can_frame frame;
 struct urb *urb;
 unsigned int slot;
 u8 *r;
 int ret;
 if (can_dropped_invalid_skb(net, skb)) return NETDEV_TX_OK;
 /* A listening channel never transmits. */
 if (c->can.ctrlmode & CAN_CTRLMODE_LISTENONLY) goto drop;
 spin_lock(&c->txlock);
 if (READ_ONCE(x->dead) || READ_ONCE(x->fault) || !c->tx_open) goto drop_locked;
 if (c->tx_head - c->tx_tail >= XL_TX_WINDOW) {
  netif_stop_queue(net);
  spin_unlock(&c->txlock);
  return NETDEV_TX_BUSY;
 }
 urb = usb_alloc_urb(0, GFP_ATOMIC);
 r = urb ? kzalloc(24, GFP_ATOMIC) : NULL;
 if (!r) { usb_free_urb(urb); goto drop_locked; }
 frame = *(struct can_frame *)skb->data;
 slot = c->tx_head % XL_TX_WINDOW;
 r[0] = 1; r[1] = c->index;
 put_unaligned_le16(XL_TX_TAG | slot, r + 2);
 put_unaligned_le32(frame.can_id & ~CAN_RTR_FLAG, r + 10);
 r[14] = can_get_cc_dlc(&frame, c->can.ctrlmode);
 r[15] = (frame.can_id & CAN_RTR_FLAG) ? 0x05 : 0x01;
 if (!(frame.can_id & CAN_RTR_FLAG))
  memcpy(r + 16, frame.data, frame.len);
 usb_fill_bulk_urb(urb, x->usb, usb_sndbulkpipe(x->usb, 3 + c->index), r, 24, xl_tx_done, c);
 urb->transfer_flags |= URB_FREE_BUFFER;
 /* can_put_echo_skb() consumes the skb, also when it fails. */
 ret = can_put_echo_skb(skb, net, slot, 0);
 if (ret) {
  net->stats.tx_dropped++;
 } else {
  usb_anchor_urb(urb, &c->tx_urbs);
  ret = usb_submit_urb(urb, GFP_ATOMIC);
  if (ret) {
   /* The worker stops the device with this status. */
   usb_unanchor_urb(urb);
   can_free_echo_skb(net, slot, NULL);
   net->stats.tx_dropped++;
   if (!READ_ONCE(c->tx_status)) WRITE_ONCE(c->tx_status, ret);
  } else {
   c->sent[slot] = frame;
   if (c->tx_head == c->tx_tail) c->deadline = jiffies + 5 * HZ;
   c->tx_head++;
   if (c->tx_head - c->tx_tail >= XL_TX_WINDOW) netif_stop_queue(net);
  }
 }
 spin_unlock(&c->txlock);
 usb_free_urb(urb);
 return NETDEV_TX_OK;
drop_locked:
 spin_unlock(&c->txlock);
drop:
 dev_kfree_skb_any(skb); net->stats.tx_dropped++;
 return NETDEV_TX_OK;
}
/* This device supports Classical CAN only. No CAN-FD/XL MTU transition. */
static int xl_change_mtu(struct net_device *net, int mtu)
{
 if (mtu != CAN_MTU)
  return -EINVAL;
 net->mtu = CAN_MTU;
 return 0;
}
/* Hardware stamps are always present. Match CAN's fixed ON/ALL policy. */
static int xl_timestamp_ioctl(struct net_device *net, struct ifreq *ifr, int cmd)
{
 struct hwtstamp_config cfg = { .tx_type = HWTSTAMP_TX_ON,
                               .rx_filter = HWTSTAMP_FILTER_ALL };
 (void)net;
 if (cmd == SIOCSHWTSTAMP) {
  if (copy_from_user(&cfg, ifr->ifr_data, sizeof(cfg))) return -EFAULT;
  if (cfg.flags) return -EINVAL;
  if (cfg.tx_type != HWTSTAMP_TX_ON || cfg.rx_filter != HWTSTAMP_FILTER_ALL)
   return -ERANGE;
 } else if (cmd != SIOCGHWTSTAMP) return -EOPNOTSUPP;
 return copy_to_user(ifr->ifr_data, &cfg, sizeof(cfg)) ? -EFAULT : 0;
}
static int xl_get_ts_info(struct net_device *net,
#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 11, 0)
                          struct kernel_ethtool_ts_info *info)
#else
                          struct ethtool_ts_info *info)
#endif
{
 (void)net;
 info->so_timestamping = SOF_TIMESTAMPING_SOFTWARE |
  SOF_TIMESTAMPING_TX_SOFTWARE | SOF_TIMESTAMPING_RX_SOFTWARE |
  SOF_TIMESTAMPING_TX_HARDWARE | SOF_TIMESTAMPING_RX_HARDWARE |
  SOF_TIMESTAMPING_RAW_HARDWARE;
 info->phc_index = -1; /* No PTP clock or host-clock synchronization. */
 info->tx_types = BIT(HWTSTAMP_TX_ON);
 info->rx_filters = BIT(HWTSTAMP_FILTER_ALL);
 return 0;
}
static const struct ethtool_ops xl_ethtool_ops = {
 .get_ts_info = xl_get_ts_info,
};
static const struct net_device_ops xl_ops = {
 .ndo_open = xl_open, .ndo_stop = xl_stop, .ndo_start_xmit = xl_xmit,
 .ndo_change_mtu = xl_change_mtu,
 .ndo_eth_ioctl = xl_timestamp_ioctl,
};
/* Read metadata once, before worker/netdev registration. Queries never start CAN. */
static int read_identity(struct xl *x)
{
 int ret;
 setup_cmd(x, 0x25, 0); x->cmd[5] = 1; x->cmd[23] = 0xff;
 ret = command(x, 24, 24); if (ret) return ret;
 setup_cmd(x, 0x10, 0); put_unaligned_le32(1, x->cmd + 4);
 put_unaligned_le32(0x4200, x->cmd + 8); put_unaligned_le32(8, x->cmd + 12);
 ret = command(x, 18, 25); if (ret) return ret;
 if (memcmp(x->reply + 4, x->cmd + 4, 12)) return -EPROTO;
 put_unaligned_le32(0x4208, x->cmd + 8); put_unaligned_le32(0xb0, x->cmd + 12);
 ret = command(x, 18, 193); if (ret) return ret;
 if (memcmp(x->reply + 4, x->cmd + 4, 12) ||
     memcmp(x->reply + 56, "Vector", 6) || memcmp(x->reply + 88, "CANcaseXL", 9)) return -EPROTO;
 /* Identity data offset 24: Windows xlGetLicenseUpdateCounter (u16 LE). */
 x->license_updates = get_unaligned_le16(x->reply + 40);
 memcpy(x->license_key, x->reply + 166, 8);
 x->serial = get_unaligned_le32(x->reply + 152);
 x->article = get_unaligned_le32(x->reply + 174);
 if (!x->serial || x->serial == U32_MAX) return -EPROTO;
 return 0;
}
/* Same fixed read sequence as Windows; executed only before netdev registration. */
static int read_licenses(struct xl *x)
{
 struct xl_lic_cipher *cipher;
 int ret;
 setup_cmd(x, 0x25, 0); x->cmd[5] = 1; x->cmd[23] = 0xff;
 ret = command(x, 24, 24); if (ret) goto out;
 setup_cmd(x, 0x10, 0); put_unaligned_le32(1, x->cmd + 4);
 put_unaligned_le32(0x6000, x->cmd + 8); put_unaligned_le32(8, x->cmd + 12);
 ret = command(x, 18, 25); if (ret) goto out;
 if (memcmp(x->reply + 4, x->cmd + 4, 12)) { ret = -EPROTO; goto out; }
 put_unaligned_le32(46, x->cmd + 12);
 ret = command(x, 18, 63); if (ret) goto out;
 if (memcmp(x->reply + 4, x->cmd + 4, 12)) { ret = -EPROTO; goto out; }
 cipher = kmalloc(sizeof(*cipher), GFP_KERNEL);
 if (!cipher) { ret = -ENOMEM; goto out; }
 x->licenses_valid = !xl_license_decode(cipher, x->license_key, x->reply + 16, x->license_mask);
 memzero_explicit(cipher, sizeof(*cipher)); kfree(cipher);
 if (!x->licenses_valid) dev_warn(&x->usb->dev, "License record unsupported or checksum invalid; license information unavailable\n");
 /* Invalid license contents never gate CAN operation; transport errors still abort. */
 ret = 0;
out:
 memzero_explicit(x->license_key, sizeof(x->license_key));
 return ret;
}
static int read_oem_licenses(struct xl *x)
{
 struct xl_lic_cipher *cipher;
 int ret;
 setup_cmd(x, 0x25, 0); x->cmd[5] = 1; x->cmd[23] = 0xff;
 ret = command(x, 24, 24); if (ret) return ret;
 setup_cmd(x, 0x10, 0); put_unaligned_le32(1, x->cmd + 4);
 put_unaligned_le32(0x6064, x->cmd + 8); put_unaligned_le32(8, x->cmd + 12);
 ret = command(x, 18, 25); if (ret) return ret;
 if (memcmp(x->reply + 4, x->cmd + 4, 12)) return -EPROTO;
 put_unaligned_le32(30, x->cmd + 12);
 ret = command(x, 18, 47); if (ret) return ret;
 if (memcmp(x->reply + 4, x->cmd + 4, 12)) return -EPROTO;
 cipher = kmalloc(sizeof(*cipher), GFP_KERNEL);
 if (!cipher) return -ENOMEM;
 x->oem_valid = !xl_oem_decode(cipher, x->serial, x->reply + 16, x->oem_mask);
 memzero_explicit(cipher, sizeof(*cipher)); kfree(cipher);
 if (!x->oem_valid) dev_warn(&x->usb->dev, "OEM license record unsupported or checksum invalid\n");
 return 0;
}
static int read_piggy(struct xl *x, unsigned int channel)
{
 unsigned long deadline = jiffies + msecs_to_jiffies(2000);
 int ret = simple(x, 4, channel, 6);
 if (ret) return ret;
 do {
  unsigned int off = 0;
  int actual = 0;
  bool found = false;
  ret = usb_bulk_msg(x->usb, usb_rcvbulkpipe(x->usb, 2), x->rx, RX_SIZE, &actual, 100);
  if (ret == -ETIMEDOUT) continue;
  if (ret) return ret;
  if (actual < 0 || actual > RX_SIZE) return -EPROTO;
  while (off < (unsigned int)actual) {
   unsigned int n, used, span, j;
   if (actual - off < 4) return -EPROTO;
   n = get_unaligned_le32(x->rx + off);
   if (n > 21) return -EPROTO;
   used = 4 + 24 * n;
   span = actual - off >= 512 ? 512 : used;
   if (used > span || span > actual - off) return -EPROTO;
   for (j = 0; j < n; j++) {
    const u8 *r = x->rx + off + 4 + 24*j;
    if (r[0] == 5 && (r[1] & 0x7f) == channel) {
     if (r[1] & 0x80) return -EOVERFLOW;
     x->piggy[channel] = get_unaligned_le16(r + 18);
     x->transceiver[channel] = get_unaligned_le16(r + 20);
     found = true;
    }
   }
   for (j = used; j < span; j++) if (x->rx[off + j]) return -EPROTO;
   off += span;
  }
  if (found) return 0;
 } while (time_before(jiffies, deadline));
 dev_err(&x->usb->dev, "no report of channel %u within 2 s after command 4\n", channel + 1);
 return -ETIMEDOUT;
}
/* All attributes are immutable probe-time snapshots; show() performs no USB I/O. */
static ssize_t serial_show(struct device *dev, struct device_attribute *attr, char *buf)
{
 struct xl_chan *c = netdev_priv(to_net_dev(dev));
 return sysfs_emit(buf, "%06u\n", c->xl->serial);
}
static DEVICE_ATTR_RO(serial);
static ssize_t article_show(struct device *dev, struct device_attribute *attr, char *buf)
{
 struct xl_chan *c = netdev_priv(to_net_dev(dev));
 return sysfs_emit(buf, "%06u\n", c->xl->article);
}
static DEVICE_ATTR_RO(article);
static ssize_t channel_show(struct device *dev, struct device_attribute *attr, char *buf)
{
 struct xl_chan *c = netdev_priv(to_net_dev(dev));
 return sysfs_emit(buf, "%u\n", c->index + 1);
}
static DEVICE_ATTR_RO(channel);
static ssize_t firmware_version_show(struct device *dev, struct device_attribute *attr, char *buf)
{
 struct xl_chan *c = netdev_priv(to_net_dev(dev));
 return sysfs_emit(buf, "%u.%u.%u\n", c->xl->firmware[0], c->xl->firmware[1], c->xl->firmware[2]);
}
static DEVICE_ATTR_RO(firmware_version);
static ssize_t piggy_type_show(struct device *dev, struct device_attribute *attr, char *buf)
{
 struct xl_chan *c = netdev_priv(to_net_dev(dev));
 return sysfs_emit(buf, "0x%04x\n", c->xl->piggy[c->index]);
}
static DEVICE_ATTR_RO(piggy_type);
static ssize_t piggy_name_show(struct device *dev, struct device_attribute *attr, char *buf)
{
 struct xl_chan *c = netdev_priv(to_net_dev(dev));
 const char *name = "unknown";
 switch (c->xl->piggy[c->index]) {
 case 0x101: name = "CANpiggy 251 (Highspeed)"; break;
 case 0x135: name = "CANpiggy 251mag (Highspeed)"; break;
 case 0x136: name = "CANpiggy 1050mag (Highspeed)"; break;
 }
 return sysfs_emit(buf, "%s\n", name);
}
static DEVICE_ATTR_RO(piggy_name);
static ssize_t transceiver_state_initial_show(struct device *dev, struct device_attribute *attr, char *buf)
{
 struct xl_chan *c = netdev_priv(to_net_dev(dev));
 return sysfs_emit(buf, "0x%04x\n", c->xl->transceiver[c->index]);
}
static DEVICE_ATTR_RO(transceiver_state_initial);
static ssize_t licenses_show(struct device *dev, struct device_attribute *attr, char *buf)
{
 struct xl_chan *c = netdev_priv(to_net_dev(dev));
 unsigned int i; int len = 0;
 if (!c->xl->licenses_valid) return sysfs_emit(buf, "unavailable\n");
 for (i = 0; i < 256; i++)
  if (c->xl->license_mask[i / 8] & BIT(i % 8))
   len += sysfs_emit_at(buf, len, "%s0x%03X", len ? " " : "", i + 1);
 return len + sysfs_emit_at(buf, len, "\n");
}
static DEVICE_ATTR_RO(licenses);
static ssize_t oem_codes_show(struct device *dev, struct device_attribute *attr, char *buf)
{
 struct xl_chan *c = netdev_priv(to_net_dev(dev));
 unsigned int base, i; int len = 0;
 if (!c->xl->oem_valid) return sysfs_emit(buf, "unavailable\n");
 for (base = 0; base < 16; base += 8) {
  if (base) len += sysfs_emit_at(buf, len, " ");
  for (i = 8; i > 0; i--) len += sysfs_emit_at(buf, len, "%02x", c->xl->oem_mask[base+i-1]);
 }
 return len + sysfs_emit_at(buf, len, "\n");
}
static DEVICE_ATTR_RO(oem_codes);
static ssize_t license_updates_show(struct device *dev, struct device_attribute *attr, char *buf)
{
 struct xl_chan *c = netdev_priv(to_net_dev(dev));
 return sysfs_emit(buf, "%u\n", (unsigned int)c->xl->license_updates);
}
static DEVICE_ATTR_RO(license_updates);
static struct attribute *xl_info_attrs[] = {
 &dev_attr_serial.attr, &dev_attr_article.attr, &dev_attr_channel.attr,
 &dev_attr_firmware_version.attr, &dev_attr_piggy_type.attr, &dev_attr_piggy_name.attr,
 &dev_attr_transceiver_state_initial.attr, &dev_attr_licenses.attr, &dev_attr_oem_codes.attr, &dev_attr_license_updates.attr, NULL
};
static const struct attribute_group xl_info_group = {
 .name = "cancasexl", .attrs = xl_info_attrs,
};

/* Opcode 0x33 tells runtime firmware and boot code apart: the boot code
 * answers with status 0x40 and a text. Marks no fault: the caller decides
 * what a missing answer means.
 */
static int firmware_state(struct xl *x)
{
 int ret, actual = 0;
 memset(x->cmd, 0, 4);
 x->cmd[0] = 0x33;
 ret = usb_bulk_msg(x->usb, usb_sndbulkpipe(x->usb, 1), x->cmd, 2, &actual, 500);
 if (!ret && actual != 2) ret = -EIO;
 if (!ret) ret = usb_bulk_msg(x->usb, usb_rcvbulkpipe(x->usb, 1), x->reply, 512, &actual, 500);
 if (ret) return ret;
 if (actual == 6 && get_unaligned_le16(x->reply) == 0xb3 && !get_unaligned_le16(x->reply + 2))
  return XL_RUNTIME;
 if (actual >= 13 && get_unaligned_le16(x->reply) == 0xb3 &&
     get_unaligned_le16(x->reply + 2) == 0x40 && !memcmp(x->reply + 4, "bootcode:", 9))
  return XL_BOOTCODE;
 dev_err(&x->usb->dev, "unknown answer to the firmware query: %*ph\n", min(actual, 16), x->reply);
 return -EPROTO;
}
/* The query is repeated while no answer comes. A configuration request sets
 * the data toggles of the host back, the device keeps its own. After an odd
 * number of packets the two disagree and one transfer per direction is
 * dropped: first the command, then the answer to the next one. Seen on the
 * device after the firmware start; the third query was answered. The query
 * changes nothing in the device.
 */
static int query_firmware(struct xl *x)
{
 int state, tries, actual;
 for (tries = 0; tries < 4; tries++) {
  state = firmware_state(x);
  if (state != -ETIMEDOUT) break;
 }
 if (tries && state >= 0) {
  /* An answer that came after its timeout must not pass for the answer to the next command. */
  for (tries = 0; tries < 4; tries++)
   if (usb_bulk_msg(x->usb, usb_rcvbulkpipe(x->usb, 1), x->reply, 512, &actual, 100)) break;
 }
 return state;
}
/* Boot code command from a buffer of its own: download packets are larger
 * than x->cmd. A failure ends the probe, there is no running device to fault.
 */
static int boot_command(struct xl *x, u8 *buf, unsigned int len, unsigned int expected)
{
 int ret, actual = 0;
 ret = usb_bulk_msg(x->usb, usb_sndbulkpipe(x->usb, 1), buf, len, &actual, 2000);
 if (!ret && actual != len) ret = -EIO;
 if (ret) return ret;
 ret = usb_bulk_msg(x->usb, usb_rcvbulkpipe(x->usb, 1), x->reply, 512, &actual, 2000);
 if (ret) return ret;
 if (actual != expected || get_unaligned_le16(x->reply) != (get_unaligned_le16(buf) | 0x80) ||
     get_unaligned_le16(x->reply + 2)) {
  dev_err(&x->usb->dev, "boot command 0x%02x: unexpected answer %*ph\n",
          buf[0], min(actual, 16), x->reply);
  return -EPROTO;
 }
 return 0;
}
/* The two boot code identities seen so far, with the field that follows. */
static bool boot_identity_known(const u8 *r)
{
 static const u8 a[12] = { 0xc1, 0, 0, 0, 0x0c, 0, 0, 3, 0xa7, 0, 0, 0 };
 static const u8 b[12] = { 0xc1, 0, 0, 0, 0x0a, 0, 6, 1, 0xa7, 0, 0, 0 };
 u32 field = get_unaligned_le32(r + 12);
 return (!memcmp(r, a, 12) && (field == 0 || field == 9)) || (!memcmp(r, b, 12) && field == 9);
}
/* Packet of the download command 0x40: final flag, RAM address, length, data. */
static unsigned int download_packet(u8 *buf, const u8 *image, unsigned int off)
{
 unsigned int size = min_t(unsigned int, XL_FIRMWARE_CHUNK, XL_FIRMWARE_SIZE - off);
 memset(buf, 0, 14);
 buf[0] = 0x40;
 buf[2] = off + size == XL_FIRMWARE_SIZE;
 put_unaligned_le32(XL_FIRMWARE_BASE + off, buf + 6);
 put_unaligned_le32(size, buf + 10);
 memcpy(buf + 14, image + off, size);
 buf[14 + size] = 0;
 return 15 + size;
}
/* Only the image of firmware 8.7.16 is sent to the device. */
static int check_image(struct xl *x, const u8 *data, size_t size)
{
 u8 digest[32];
 if (size != XL_FIRMWARE_SIZE) {
  dev_err(&x->usb->dev, "firmware %s: %zu bytes, expected %u\n", XL_FIRMWARE, size, XL_FIRMWARE_SIZE);
  return -EINVAL;
 }
 sha256(data, size, digest);
 if (memcmp(digest, xl_firmware_sha256, sizeof(digest))) {
  dev_err(&x->usb->dev, "firmware %s is not the image of firmware 8.7.16 (SHA-256)\n", XL_FIRMWARE);
  return -EINVAL;
 }
 return 0;
}
/* Boot code in configuration 2: identity, download to RAM, start request.
 * The started firmware sets up its USB side anew, so the configuration is
 * set once more. Measured on the device: no detour over configuration 0.
 */
static int load_firmware(struct xl *x)
{
 const struct firmware *fw;
 unsigned int off;
 u8 *buf;
 int ret = request_firmware(&fw, XL_FIRMWARE, &x->usb->dev);
 if (ret) {
  dev_err(&x->usb->dev, "firmware %s not available (%d): run kernel/install-autostart.sh\n",
          XL_FIRMWARE, ret);
  return ret;
 }
 buf = kzalloc(16 + XL_FIRMWARE_CHUNK, GFP_KERNEL);
 ret = buf ? check_image(x, fw->data, fw->size) : -ENOMEM;
 if (ret) goto out;
 buf[0] = 0x41;
 ret = boot_command(x, buf, 60, 60);
 if (ret) {
  dev_err(&x->usb->dev, "boot code identity query failed: %d\n", ret);
  goto out;
 }
 if (!boot_identity_known(x->reply)) {
  dev_err(&x->usb->dev, "unknown boot code identity: %*ph\n", 16, x->reply);
  ret = -ENODEV;
  goto out;
 }
 for (off = 0; off < XL_FIRMWARE_SIZE; off += XL_FIRMWARE_CHUNK) {
  ret = boot_command(x, buf, download_packet(buf, fw->data, off), 6);
  if (ret) {
   dev_err(&x->usb->dev, "firmware download failed at offset %u: %d\n", off, ret);
   goto out;
  }
 }
 ret = usb_control_msg(x->usb, usb_sndctrlpipe(x->usb, 0), 1,
                       USB_DIR_OUT | USB_TYPE_VENDOR | USB_RECIP_DEVICE, 1, 0, NULL, 0, 2000);
 if (ret < 0) {
  dev_err(&x->usb->dev, "firmware start request failed: %d\n", ret);
  goto out;
 }
 msleep(100);
 ret = usb_reset_configuration(x->usb);
 if (ret) dev_err(&x->usb->dev, "setting configuration 2 after the firmware start failed: %d\n", ret);
out:
 kfree(buf);
 release_firmware(fw);
 return ret;
}
/* Bring the device to runtime firmware. *cold tells init_runtime() that the
 * firmware was started here and its channels were never set up.
 */
static int prepare_firmware(struct xl *x, bool *cold)
{
 int state = query_firmware(x);
 if (state == -ETIMEDOUT) {
  /* The device stays silent. A USB reset restarts its boot code; the
   * RAM firmware does not survive it.
   */
  dev_info(&x->usb->dev, "no answer to the firmware query: USB reset\n");
  state = usb_reset_device(x->usb);
  if (!state) state = query_firmware(x);
 }
 if (state < 0) {
  dev_err(&x->usb->dev, "firmware query failed: %d\n", state);
  return state;
 }
 if (state == XL_RUNTIME) return 0;
 state = load_firmware(x);
 if (state) return state;
 state = query_firmware(x);
 if (state != XL_RUNTIME) {
  dev_err(&x->usb->dev, "firmware does not answer after its start: %d\n", state);
  return state < 0 ? state : -EIO;
 }
 *cold = true;
 dev_info(&x->usb->dev, "firmware loaded from %s\n", XL_FIRMWARE);
 return 0;
}
/* Events nobody read are read and dropped until the endpoint stays empty:
 * those of channels that ran on without a reader and the answers to the
 * flush records.
 */
static int discard_events(struct xl *x)
{
 unsigned long until = jiffies + msecs_to_jiffies(2000);
 unsigned int quiet = 0;
 do {
  int actual = 0;
  int ret = usb_bulk_msg(x->usb, usb_rcvbulkpipe(x->usb, 2), x->rx, RX_SIZE, &actual, 20);
  if (ret && ret != -ETIMEDOUT) {
   dev_err(&x->usb->dev, "reading the event endpoint empty failed: %d\n", ret);
   return ret;
  }
  /* A transfer with count 0 carries no event. */
  if (actual > 4 || (actual == 4 && get_unaligned_le32(x->rx))) quiet = 0;
  else if (++quiet == 3) return 0;
 } while (time_before(jiffies, until));
 dev_err(&x->usb->dev, "the event endpoint did not run empty within 2 s\n");
 return -ETIMEDOUT;
}
/* Firmware found running: a channel may still run, with frames in its
 * transmit queue and with events nobody read. Seen after a device fault with
 * both channels running: the report of command 4 did not arrive and the next
 * probe ended with -110. Both channels are stopped and their transmit queues
 * emptied, then the event endpoint is read empty. A refused stop means the
 * channel does not run.
 */
static int quiesce(struct xl *x)
{
 unsigned int i;
 int ret = 0;
 for (i = 0; i < 2 && !ret; i++) {
  ret = simple(x, 0x19, i, 4);
  if (ret == -EBADE) ret = 0;
  if (!ret) ret = flush_tx(x, i);
 }
 return ret ? ret : discard_events(x);
}
/* cold: the firmware was started a moment ago and no channel runs, so the
 * channel stop is left out; such firmware was seen to refuse it. first: the
 * probe; identity and licenses are read once.
 */
static int init_runtime(struct xl *x, bool cold, bool first)
{
 unsigned int i;
 int ret = simple(x, 0x33, 0, 2);
 if (!ret) ret = simple(x, 0x2a, 0, 8);
 if (ret) return ret;
 setup_cmd(x, 0x24, 0);
 ret = command(x, 24, 24);
 if (ret) return ret;
 if (get_unaligned_le32(x->reply + 4) != 8 || get_unaligned_le32(x->reply + 8) != 7 ||
     get_unaligned_le32(x->reply + 12) != 16) return -EPROTO;
 for (i = 0; i < 3; i++) x->firmware[i] = get_unaligned_le32(x->reply + 4 + 4*i);
 if (!cold) { ret = quiesce(x); if (ret) return ret; }
 for (i = 0; i < 2; i++) { ret = read_piggy(x, i); if (ret) return ret; }
 if (first) {
  ret = read_identity(x); if (ret) return ret;
  ret = read_licenses(x); if (ret) return ret;
  ret = read_oem_licenses(x); if (ret) return ret;
 }
 ret = simple(x, 5, 1, 4);
 if (!ret) ret = simple(x, 0x31, 0, 8);
 if (ret) return ret;
 setup_cmd(x, 0x2a, 0); put_unaligned_le32(250, x->cmd + 4);
 ret = command(x, 8, 6);
 for (i = 0; i < 2 && !ret; i++) {
  ret = simple(x, 0x23, i, 12);
  if (!ret) ret = filter(x, i, false);
 }
 return ret;
}
static void release(struct xl *x)
{
 kfree(x->cmd); kfree(x->reply); kfree(x->rx); kfree(x->tx);
 usb_put_dev(x->usb); kfree(x);
}
/* Recovery after a device fault. Worker only, io held.
 *
 * While the firmware answers: both channels are stopped, their transmit
 * queues and the event endpoint emptied and the runtime is set up again
 * (init_runtime with firmware found running). When the firmware does not
 * answer or that way fails: USB reset. The reset ends the RAM firmware, the
 * boot code answers and the image is loaded as in the probe.
 *
 * The interfaces stay registered on both ways, sockets and settings stay. A
 * channel that ran is started again and reports CAN_ERR_RESTARTED. Frames
 * and events of the time in between are lost.
 */

/* Answers to commands of the time before the fault are read away. */
static void discard_replies(struct xl *x)
{
 int actual, tries;
 for (tries = 0; tries < 8; tries++)
  if (usb_bulk_msg(x->usb, usb_rcvbulkpipe(x->usb, 1), x->reply, 512, &actual, 100)) break;
}
/* The USB reset and the configuration request after the firmware start need
 * the device lock. An unbind holds it while it waits for io:
 * usb_lock_device_for_reset() gives up then.
 */
static int reload_firmware(struct xl *x, bool reset, bool *cold)
{
 int ret = usb_lock_device_for_reset(x->usb, x->intf);
 if (ret) return ret;
 x->self_reset = true;
 if (reset) {
  dev_info(&x->usb->dev, "recovery: USB reset\n");
  ret = usb_reset_device(x->usb);
  if (ret) dev_err(&x->usb->dev, "USB reset failed: %d\n", ret);
 }
 if (!ret) ret = prepare_firmware(x, cold);
 x->self_reset = false;
 usb_unlock_device(x->usb);
 return ret;
}
static int recover_once(struct xl *x)
{
 bool cold = false;
 int state, ret;
 x->fault = false;
 discard_replies(x);
 state = query_firmware(x);
 ret = state == XL_RUNTIME && !test_soft_fails() ? init_runtime(x, false, false) : -ENXIO;
 if (ret) {
  if (state == XL_RUNTIME)
   dev_warn(&x->usb->dev, "recovery without a USB reset failed: %d\n", ret);
  x->fault = false;
  ret = reload_firmware(x, state != XL_BOOTCODE, &cold);
  if (!ret) ret = init_runtime(x, cold, false);
 }
 if (!ret && test_attempt_fails()) ret = -EIO;
 return ret;
}
/* The runtime is set up and both channels are stopped: those that ran when
 * the device faulted are started, then both interfaces are attached.
 */
static int resume_channels(struct xl *x)
{
 unsigned int i;
 for (i = 0; i < 2; i++) {
  struct xl_chan *c = netdev_priv(x->net[i]);
  unsigned long flags;
  int ret;
  if (!c->resume) continue;
  ret = start_hw(c);
  if (ret == -EBADE) {
   start_refused(c);
   if (x->fault) return -EIO;
   c->resume = false;
   dev_warn(&x->usb->dev, "channel %u not started again: setting refused; down/up required\n",
            c->index + 1);
   continue;
  }
  if (ret) return ret;
  spin_lock_irqsave(&c->berr_lock, flags);
  c->bec_valid = false;
  spin_unlock_irqrestore(&c->berr_lock, flags);
  c->tx_restarts = 0;
  c->diagnostic_armed = false;
  c->active = true;
  c->can.state = CAN_STATE_ERROR_ACTIVE;
  open_tx(c);
 }
 for (i = 0; i < 2; i++) {
  struct xl_chan *c = netdev_priv(x->net[i]);
  struct can_frame *cf;
  struct sk_buff *skb;
  if (!c->resume) {
   netif_device_attach(c->net);
   continue;
  }
  c->resume = false;
  c->can.can_stats.restarts++;
  netif_carrier_on(c->net);
  netif_device_attach(c->net);
  skb = alloc_can_err_skb(c->net, &cf);
  if (skb) {
   cf->can_id |= CAN_ERR_RESTARTED;
   c->net->stats.rx_packets++; c->net->stats.rx_bytes += CAN_ERR_DLC;
   netif_rx(skb);
  } else c->net->stats.rx_dropped++;
  dev_info(&x->usb->dev, "channel %u started again\n", c->index + 1);
 }
 return 0;
}
/* Called by the worker once x->recover_at has passed. A failed attempt is
 * followed by the next one a second later; with the attempts of the window
 * used up the device stays faulted, as it did up to 0.2.1 after any fault.
 */
static void recover_device(struct xl *x)
{
 unsigned int i;
 int ret;
 if (x->usb->state == USB_STATE_NOTATTACHED) {
  /* Unplugged: the disconnect follows. */
  x->recover_at = jiffies + HZ;
  return;
 }
 if (!x->recover_attempts || time_after(jiffies, x->recover_since + XL_RECOVER_SECONDS * HZ)) {
  x->recover_since = jiffies;
  x->recover_attempts = 0;
 }
 if (x->recover_attempts >= XL_RECOVER_ATTEMPTS) {
  x->fault = true;
  x->recover = false;
  for (i = 0; i < 2; i++) {
   struct xl_chan *c = netdev_priv(x->net[i]);
   c->resume = false;
  }
  test_recovery_done();
  dev_err(&x->usb->dev, "%u recovery attempts within %u s are used up; replug required\n",
          XL_RECOVER_ATTEMPTS, XL_RECOVER_SECONDS);
  return;
 }
 x->recover_attempts++;
 dev_info(&x->usb->dev, "recovery attempt %u of %u\n", x->recover_attempts, XL_RECOVER_ATTEMPTS);
 ret = recover_once(x);
 if (!ret) ret = resume_channels(x);
 if (ret) {
  dev_err(&x->usb->dev, "recovery attempt %u failed: %d\n", x->recover_attempts, ret);
  fault_device(x, ret);
  x->recover_at = jiffies + HZ;
  return;
 }
 x->recover = false;
 test_recovery_done();
 dev_info(&x->usb->dev, "device recovered\n");
}
/* A USB reset from outside: usbfs or the USB core. With these two callbacks
 * the driver stays bound and the interfaces stay registered. The reset ends
 * the RAM firmware, so the device counts as faulted from here on and the
 * worker loads the firmware again after xl_post_reset(). A reset by the
 * worker itself and one during the probe need nothing here.
 */
static int xl_pre_reset(struct usb_interface *intf)
{
 struct xl *x = usb_get_intfdata(intf);
 if (!x || x->self_reset) return 0;
 mutex_lock(&x->io);
 if (!x->dead && (!x->fault || x->recover)) {
  dev_info(&x->usb->dev, "USB reset from outside\n");
  x->reset_pending = true;
  fault_device(x, -ECONNRESET);
 }
 mutex_unlock(&x->io);
 return 0;
}
static int xl_post_reset(struct usb_interface *intf)
{
 struct xl *x = usb_get_intfdata(intf);
 if (!x || x->self_reset) return 0;
 mutex_lock(&x->io);
 if (x->reset_pending) {
  x->reset_pending = false;
  x->recover_at = jiffies + msecs_to_jiffies(250);
 }
 mutex_unlock(&x->io);
 return 0;
}
static int xl_probe(struct usb_interface *intf, const struct usb_device_id *id)
{
 struct usb_device *usb = interface_to_usbdev(intf);
 struct xl *x;
 unsigned int i, registered = 0, endpoints = 0;
 bool cold = false;
 int ret;
 if (std_filter[0] > 2 || std_filter[1] > 2) return -EINVAL;
 if (intf->cur_altsetting->desc.bInterfaceNumber != 0) return -ENODEV;
 if (usb->actconfig->desc.bConfigurationValue == 1) {
  /* Configuration after power-up: command endpoints only. Firmware and
   * CAN run in configuration 2. The USB core switches from its work
   * queue, then this probe runs again for the new interface.
   */
  if (usb->descriptor.bNumConfigurations < 2) {
   dev_err(&intf->dev, "boot code reports one configuration (hardware version 2): not supported\n");
   return -ENODEV;
  }
  ret = usb_driver_set_configuration(usb, 2);
  if (ret) dev_err(&intf->dev, "request for configuration 2 failed: %d\n", ret);
  return -ENODEV;
 }
 if (usb->actconfig->desc.bConfigurationValue != 2) return -ENODEV;
 for (i = 0; i < intf->cur_altsetting->desc.bNumEndpoints; i++) {
  struct usb_endpoint_descriptor *e = &intf->cur_altsetting->endpoint[i].desc;
  if (!usb_endpoint_xfer_bulk(e) || usb_endpoint_maxp(e) != 512) return -ENODEV;
  switch (e->bEndpointAddress) {
  case 1: endpoints |= 1; break; case 0x81: endpoints |= 2; break;
  case 0x82: endpoints |= 4; break; case 3: endpoints |= 8; break;
  case 4: endpoints |= 16; break; default: return -ENODEV;
  }
 }
 if (endpoints != 31) return -ENODEV;
 x = kzalloc(sizeof(*x), GFP_KERNEL);
 if (!x) return -ENOMEM;
 x->usb = usb_get_dev(usb); x->intf = intf; mutex_init(&x->io);
 x->cmd = kmalloc(512, GFP_KERNEL); x->reply = kmalloc(512, GFP_KERNEL);
 x->rx = kmalloc(RX_SIZE, GFP_KERNEL); x->tx = kmalloc(24, GFP_KERNEL);
 ret = -ENOMEM;
 if (!x->cmd || !x->reply || !x->rx || !x->tx) goto fail;
 ret = prepare_firmware(x, &cold);
 if (ret) goto fail;
 ret = init_runtime(x, cold, true);
 if (ret) goto fail;
 for (i = 0; i < 2; i++) {
  struct net_device *net = alloc_candev(sizeof(struct xl_chan), XL_TX_WINDOW);
  struct xl_chan *c;
  if (!net) { ret = -ENOMEM; goto fail; }
  x->net[i] = net; c = netdev_priv(net);
  c->xl = x; c->net = net; c->index = i; spin_lock_init(&c->txlock);
  spin_lock_init(&c->berr_lock);
  init_usb_anchor(&c->tx_urbs);
  c->can.do_get_berr_counter = xl_get_berr_counter;
  c->can.do_set_mode = xl_set_mode;
  c->can.ctrlmode_supported = CAN_CTRLMODE_CC_LEN8_DLC | CAN_CTRLMODE_LISTENONLY;
  c->can.state = CAN_STATE_STOPPED;
  c->can.clock.freq = XL_CAN_CLOCK;
  c->can.bittiming_const = &xl_bittiming_const;
  c->can.bitrate_max = 1000000;
  net->ethtool_ops = &xl_ethtool_ops;
  net->netdev_ops = &xl_ops; net->flags |= IFF_ECHO;
  /* Largest uint32 serial produces a 15-character name, within IFNAMSIZ. */
  snprintf(net->name, IFNAMSIZ, "can%06u_%u", x->serial, i + 1);
  net->sysfs_groups[0] = &xl_info_group;
  SET_NETDEV_DEV(net, &intf->dev);
 }
 /* Start worker before exposing devices; both are initially inactive. */
 x->thread = kthread_run(worker, x, "cancasexl-usb");
 if (IS_ERR(x->thread)) { ret = PTR_ERR(x->thread); x->thread = NULL; goto fail; }
 for (i = 0; i < 2; i++) {
  ret = register_candev(x->net[i]);
  if (ret) goto fail;
  registered++;
 }
 mutex_lock(&x->io); x->ready = true; mutex_unlock(&x->io);
 usb_set_intfdata(intf, x);
 dev_info(&intf->dev, "experimental runtime driver: %s ch1, %s ch2\n", x->net[0]->name, x->net[1]->name);
 return 0;
fail:
 if (x->thread) kthread_stop(x->thread);
 while (registered) unregister_candev(x->net[--registered]);
 for (i = 0; i < 2; i++) if (x->net[i]) free_candev(x->net[i]);
 release(x); return ret;
}
static void xl_disconnect(struct usb_interface *intf)
{
 struct xl *x = usb_get_intfdata(intf);
 unsigned int i;
 usb_set_intfdata(intf, NULL);
 mutex_lock(&x->io);
 /* Manual unbind/module unload must stop physical CAN before dropping USB.
  * Physical unplug may already have changed the USB state or faulted I/O. */
 if (x->usb->state != USB_STATE_NOTATTACHED && !x->fault) {
  for (i = 0; i < 2; i++) {
   struct xl_chan *c = netdev_priv(x->net[i]);
   if (c->active && stop_hw(c)) {
    dev_warn(&x->usb->dev, "hardware stop failed; unplug device\n");
    break;
   }
  }
 }
 x->dead = true;
 mutex_unlock(&x->io);
 kthread_stop(x->thread);
 for (i = 0; i < 2; i++) { unregister_candev(x->net[i]); free_candev(x->net[i]); }
 release(x);
}
static const struct usb_device_id xl_ids[] = {
 { USB_DEVICE_INTERFACE_NUMBER(0x1248, 0x1001, 0) }, { }
};
MODULE_DEVICE_TABLE(usb, xl_ids);
/* soft_unbind: the USB core leaves the endpoints usable until disconnect()
 * returns. Without it the channel stop of rmmod or unbind never reaches the
 * device and a running channel keeps acknowledging on the bus.
 * pre_reset and post_reset: without them the USB core unbinds the driver for
 * every USB reset and the interfaces are registered anew.
 */
static struct usb_driver xl_driver = {
 .name = "cancasexl", .probe = xl_probe, .disconnect = xl_disconnect, .id_table = xl_ids,
 .pre_reset = xl_pre_reset, .post_reset = xl_post_reset,
 .soft_unbind = 1,
};
module_usb_driver(xl_driver);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Experimental CANcase XL SocketCAN driver");
MODULE_VERSION("0.2.2");

