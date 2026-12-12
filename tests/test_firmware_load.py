"""Compile the actual firmware loading and command functions against a simulated device."""
from pathlib import Path
import subprocess
import tempfile
source = (Path(__file__).resolve().parents[1] / 'kernel/cancasexl.c').read_text()
command = source[source.index('/* Three results. 0:'):source.index('static void setup_cmd(')]
loading = source[source.index('/* Opcode 0x33 tells runtime firmware'):source.index('/* Events nobody read are read and dropped')]
setup = source[source.index('/* cold: the firmware was started a moment ago'):source.index('static void release(struct xl *x)')]
prefix = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
typedef uint8_t u8; typedef uint16_t u16; typedef uint32_t u32;
#define GFP_KERNEL 0
#define XL_FIRMWARE "cancasexl/cancasexl-8.7.16.bin"
#define XL_FIRMWARE_SIZE 145738
#define XL_FIRMWARE_BASE 0x15000
#define XL_FIRMWARE_CHUNK 1265
enum { XL_RUNTIME, XL_BOOTCODE };
#define USB_DIR_OUT 0
#define USB_TYPE_VENDOR 0x40
#define USB_RECIP_DEVICE 0
#define min(a, b) ((a) < (b) ? (a) : (b))
#define min_t(t, a, b) ((t)(a) < (t)(b) ? (t)(a) : (t)(b))
struct device { int unused; };
struct usb_device { struct device dev; };
struct firmware { size_t size; const u8 *data; };
struct xl { struct usb_device *usb; u8 *cmd, *reply; bool dead, fault; };
static u16 get_unaligned_le16(const u8 *p) { return (u16)(p[0] | p[1] << 8); }
static u32 get_unaligned_le32(const u8 *p) { return p[0] | p[1] << 8 | p[2] << 16 | (u32)p[3] << 24; }
static void put_unaligned_le32(u32 v, u8 *p) { for (int i = 0; i < 4; i++) p[i] = (u8)(v >> (8 * i)); }
static unsigned errors, warnings;
#define dev_err(dev, ...) ((void)(dev), (void)errors++)
#define dev_warn(dev, ...) ((void)(dev), (void)warnings++)
#define dev_info(dev, ...) ((void)(dev))
static void *kzalloc(size_t n, int flags) { (void)flags; return calloc(1, n); }
static void kfree(void *p) { free(p); }
static unsigned slept;
static void msleep(unsigned ms) { slept += ms; }

/* The image and its digest: the stand-in digest is the first byte. */
static u8 image[XL_FIRMWARE_SIZE];
static const u8 xl_firmware_sha256[32] = { 0x5a };
static void sha256(const u8 *data, size_t n, u8 *out) { (void)n; memset(out, 0, 32); out[0] = data[0]; }
static struct firmware file = { XL_FIRMWARE_SIZE, image };
static int file_result;
static unsigned requested, released;
static int request_firmware(const struct firmware **fw, const char *name, struct device *dev)
{
 (void)dev;
 assert(!strcmp(name, "cancasexl/cancasexl-8.7.16.bin"));
 requested++;
 if (file_result) return file_result;
 *fw = &file;
 return 0;
}
static void release_firmware(const struct firmware *fw) { assert(fw == &file); released++; }

/* Simulated device. */
static struct {
 bool runtime;          /* runtime firmware answers, else boot code */
 unsigned swallow;      /* commands that get no answer */
 bool toggles;          /* data toggles disagree after the start: one transfer lost per direction */
 bool silent;           /* the started firmware answers nothing */
 unsigned drop_out, drop_in, late;
 u32 identity_field;    /* field after the boot code identity */
 int refuse_chunk;      /* download packet refused, -1 for none */
 bool start_works;      /* start request leads to runtime firmware */
 u8 status;             /* status of runtime commands other than 0x33 */
 unsigned reply_len;    /* length of that answer */
 int write_error;       /* USB error of the next command write */
 u8 ram[XL_FIRMWARE_SIZE];
 unsigned chunks, finals, next, starts, start_after, configs, resets, commands, identities;
 bool started, answer;
 u8 last[1400];
 unsigned last_len;
} d;
static void device(bool runtime)
{
 memset(&d, 0, sizeof(d));
 d.runtime = runtime; d.refuse_chunk = -1; d.start_works = true; d.reply_len = 6;
 file.size = XL_FIRMWARE_SIZE; file_result = 0; requested = released = errors = warnings = slept = 0;
 for (unsigned i = 0; i < XL_FIRMWARE_SIZE; i++) image[i] = (u8)(i * 7 + (i >> 8));
 image[0] = 0x5a;
}
static int usb_sndbulkpipe(struct usb_device *u, int ep) { (void)u; return ep; }
static int usb_rcvbulkpipe(struct usb_device *u, int ep) { (void)u; return 0x80 | ep; }
static int usb_sndctrlpipe(struct usb_device *u, int ep) { (void)u; return ep; }
static int usb_bulk_msg(struct usb_device *u, int pipe, void *data, int len, int *actual, int timeout)
{
 u8 *p = data;
 (void)u;
 assert(timeout == 2000 || timeout == 500 || timeout == 100);
 if (pipe == 1) {
  if (d.write_error) return d.write_error;
  assert(len > 0 && len <= (int)sizeof(d.last));
  assert(timeout == (p[0] == 0x33 && len == 2 ? 500 : 2000));
  d.commands++;
  *actual = len;
  /* A dropped command never reaches the device; a dropped answer only fits the query. */
  if (d.drop_out) { d.drop_out--; d.answer = false; return 0; }
  d.answer = !d.started && !d.swallow;
  if (d.swallow) d.swallow--;
  else if (d.drop_in) { assert(p[0] == 0x33); d.drop_in--; d.answer = false; }
  memcpy(d.last, p, (size_t)len); d.last_len = (unsigned)len;
  return 0;
 }
 assert(pipe == 0x81 && len == 512);
 if (timeout == 100) {
  /* Reading the command answers empty: only answers that came too late are left. */
  assert(!d.answer);
  if (!d.late) return -ETIMEDOUT;
  d.late--; memset(p, 0, 512); p[0] = 0xb3; *actual = 6;
  return 0;
 }
 if (!d.answer) return -ETIMEDOUT;
 d.answer = false;
 memset(p, 0, 512);
 p[0] = d.last[0] | 0x80;
 if (d.last[0] == 0x33) {
  assert(d.last_len == 2);
  if (d.runtime) { *actual = 6; return 0; }
  p[2] = 0x40; memcpy(p + 4, "bootcode: cmd not implemented", 29); *actual = 33;
  return 0;
 }
 if (d.runtime) { p[2] = d.status; *actual = (int)d.reply_len; return 0; }
 if (d.last[0] == 0x41) {
  static const u8 id[12] = { 0xc1, 0, 0, 0, 0x0c, 0, 0, 3, 0xa7, 0, 0, 0 };
  assert(d.last_len == 60);
  d.identities++;
  memcpy(p, id, 12); put_unaligned_le32(d.identity_field, p + 12); *actual = 60;
  return 0;
 }
 assert(d.last[0] == 0x40);
 {
  u32 address = get_unaligned_le32(d.last + 6), size = get_unaligned_le32(d.last + 10);
  assert(d.last_len == 15 + size && size <= 1265 && address == 0x15000 + d.next);
  assert(d.last[1] == 0 && d.last[3] == 0 && d.last[4] == 0 && d.last[5] == 0 && d.last[14 + size] == 0);
  if ((int)d.chunks == d.refuse_chunk) { p[2] = 1; *actual = 6; return 0; }
  memcpy(d.ram + d.next, d.last + 14, size);
  d.next += size; d.chunks++;
  assert(d.last[2] == (d.next == XL_FIRMWARE_SIZE));
  d.finals += d.last[2];
  *actual = 6;
 }
 return 0;
}
static int usb_control_msg(struct usb_device *u, int pipe, u8 request, u8 type, u16 value, u16 index,
                           void *data, u16 size, int timeout)
{
 (void)u; (void)timeout;
 assert(pipe == 0 && request == 1 && type == 0x40 && value == 1 && index == 0 && !data && !size);
 d.starts++; d.start_after = d.chunks;
 d.started = true;
 return 0;
}
static int usb_reset_configuration(struct usb_device *u)
{
 (void)u;
 assert(slept >= 100);
 d.configs++;
 if (d.started) {
  d.started = false; d.runtime = d.start_works;
  if (d.toggles) d.drop_out = d.drop_in = 1;
  if (d.silent) d.swallow = 100;
 }
 return 0;
}
/* A USB reset: both sides in step again, the RAM firmware is gone. */
static int usb_reset_device(struct usb_device *u)
{
 (void)u;
 d.resets++; d.swallow = d.drop_out = d.drop_in = 0; d.runtime = false; d.started = false;
 return 0;
}
'''
checks = r'''
int main(void) {
 static u8 cmd[512], reply[512];
 struct usb_device usb;
 struct xl x = { .usb = &usb, .cmd = cmd, .reply = reply };
 bool cold;

 /* Runtime firmware answers: nothing is loaded. */
 device(true); cold = false;
 assert(prepare_firmware(&x, &cold) == 0 && !cold && d.commands == 1 && !requested && !d.chunks && !x.fault);

 /* Boot code: identity, 116 packets to 0x15000, start, configuration set again. */
 device(false); cold = false;
 assert(prepare_firmware(&x, &cold) == 0 && cold && d.runtime);
 assert(d.identities == 1 && d.chunks == 116 && d.finals == 1 && d.next == XL_FIRMWARE_SIZE);
 assert(!memcmp(d.ram, image, XL_FIRMWARE_SIZE));
 assert(d.starts == 1 && d.start_after == 116 && d.configs == 1 && !d.resets);
 assert(requested == 1 && released == 1 && !errors && !x.fault);

 /* Queries without an answer: the query is repeated, no USB reset. */
 device(true); d.swallow = 2; cold = false;
 assert(prepare_firmware(&x, &cold) == 0 && !cold && d.commands == 3 && !d.resets && !requested);
 device(false); d.swallow = 3; cold = false;
 assert(prepare_firmware(&x, &cold) == 0 && cold && !d.resets && d.chunks == 116 && d.runtime);
 /* An answer that came after its timeout is read away before the next command. */
 device(true); d.swallow = 1; d.late = 1; cold = false;
 assert(prepare_firmware(&x, &cold) == 0 && !cold && d.commands == 2 && !d.late && !d.resets);
 device(true); d.late = 1; cold = false;
 assert(prepare_firmware(&x, &cold) == 0 && d.commands == 1 && d.late == 1);  /* answered at once: nothing read away */
 /* No answer to four queries: one USB reset, then the boot code answers and the firmware is loaded. */
 device(false); d.swallow = 4; cold = false;
 assert(prepare_firmware(&x, &cold) == 0 && cold && d.resets == 1 && d.chunks == 116 && d.runtime);
 device(true); d.swallow = 4; cold = false;
 assert(prepare_firmware(&x, &cold) == 0 && cold && d.resets == 1 && d.chunks == 116 && d.runtime);
 /* Still no answer after the reset: failure, nothing loaded. */
 device(false); d.write_error = -ETIMEDOUT; cold = false;
 assert(prepare_firmware(&x, &cold) == -ETIMEDOUT && !cold && d.resets == 1 && !requested);

 /* Data toggles disagree after the start: the first query is lost, then the
  * answer to the second, the third is answered. No second download. */
 device(false); d.toggles = true; cold = false;
 assert(prepare_firmware(&x, &cold) == 0 && cold && d.runtime && !d.resets);
 assert(d.commands == 1 + 1 + 116 + 3 && d.chunks == 116 && d.starts == 1 && d.configs == 1 && !errors);
 /* The started firmware stays silent: failure after four queries. */
 device(false); d.silent = true; cold = false;
 assert(prepare_firmware(&x, &cold) == -ETIMEDOUT && !cold && d.commands == 1 + 1 + 116 + 4 && !d.resets && errors == 1);

 /* Image missing, wrong length, wrong digest: nothing reaches the device. */
 device(false); file_result = -ENOENT;
 assert(prepare_firmware(&x, &cold) == -ENOENT && d.commands == 1 && !released && errors == 1);
 device(false); file.size = XL_FIRMWARE_SIZE - 1;
 assert(prepare_firmware(&x, &cold) == -EINVAL && d.commands == 1 && released == 1 && errors == 1);
 device(false); image[0] = 0x5b;
 assert(prepare_firmware(&x, &cold) == -EINVAL && d.commands == 1 && released == 1 && errors == 1);

 /* Boot code identities: field 0 and 9 are known, anything else stops before the download. */
 device(false); d.identity_field = 9;
 assert(prepare_firmware(&x, &cold) == 0 && d.chunks == 116);
 device(false); d.identity_field = 5;
 assert(prepare_firmware(&x, &cold) == -ENODEV && d.identities == 1 && !d.chunks && !d.starts && released == 1);
 {
  static const u8 b[16] = { 0xc1, 0, 0, 0, 0x0a, 0, 6, 1, 0xa7, 0, 0, 0, 9 };
  u8 other[16];
  assert(boot_identity_known(b));
  memcpy(other, b, 16); other[12] = 0; assert(!boot_identity_known(other));
  memcpy(other, b, 16); other[4] = 0x0b; assert(!boot_identity_known(other));
 }

 /* A refused download packet ends the download: no start request. */
 device(false); d.refuse_chunk = 3;
 assert(prepare_firmware(&x, &cold) == -EPROTO && d.chunks == 3 && !d.starts && !d.configs && released == 1);

 /* The boot code still answers after the start: failure. */
 device(false); d.start_works = false; cold = false;
 assert(prepare_firmware(&x, &cold) == -EIO && !cold && d.starts == 1 && d.configs == 1);

 /* Download packets: address, length, final flag. */
 {
  u8 buf[1281];
  memset(buf, 0xff, sizeof(buf));
  assert(download_packet(buf, image, 0) == 1280 && buf[0] == 0x40 && buf[2] == 0);
  assert(get_unaligned_le32(buf + 6) == 0x15000 && get_unaligned_le32(buf + 10) == 1265);
  assert(!memcmp(buf + 14, image, 1265) && buf[1279] == 0);
  assert(download_packet(buf, image, 115 * 1265) == 15 + 263 && buf[2] == 1);
  assert(get_unaligned_le32(buf + 6) == 0x15000 + 115 * 1265 && get_unaligned_le32(buf + 10) == 263);
  assert(!memcmp(buf + 14, image + 115 * 1265, 263) && buf[14 + 263] == 0);
 }

 /* command(): accepted, refused by the firmware, protocol error, USB error. */
 device(true); memset(cmd, 0, 512); cmd[0] = 0x1c; cmd[2] = 1;
 assert(command(&x, 8, 6) == 0 && !x.fault && !warnings && !errors);
 d.status = 3; d.reply_len = 7;
 assert(command(&x, 8, 6) == -EBADE && !x.fault && warnings == 1 && !errors);
 assert(reply[0] == 0x9c && reply[2] == 3);
 assert(command(&x, 8, 6) == -EBADE && !x.fault);     /* the device stays usable */
 d.status = 0; d.reply_len = 7;
 assert(command(&x, 8, 6) == -EPROTO && x.fault && errors);
 assert(command(&x, 8, 6) == -ENODEV && d.commands == 4);  /* a faulted device gets no command */
 x.fault = false; d.reply_len = 6; d.swallow = 1;
 assert(command(&x, 8, 6) == -ETIMEDOUT && x.fault);
 x.fault = false; d.write_error = -EPIPE;
 assert(command(&x, 8, 6) == -EPIPE && x.fault);
 x.fault = false; x.dead = true;
 assert(command(&x, 8, 6) == -ENODEV);
 return 0;
}
'''
# Runtime setup: the order of the commands with firmware found running and with firmware just started,
# in the probe and in a recovery. The channel stop before it is in tests/test_recovery.py.
setup_prefix = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
typedef uint8_t u8; typedef uint16_t u16; typedef uint32_t u32;
struct xl { u8 *cmd, *reply; u32 firmware[3]; };
static u32 get_unaligned_le32(const u8 *p) { return p[0] | p[1] << 8 | p[2] << 16 | (u32)p[3] << 24; }
static void put_unaligned_le32(u32 v, u8 *p) { for (int i = 0; i < 4; i++) p[i] = (u8)(v >> (8 * i)); }
/* Every step is one entry: opcode, 0x100 + n for the read functions or 0x200 for the channel stop
 * with the emptying of the queues, plus the channel in the high byte. */
static unsigned seq[40], count, fail_at = ~0u;
static int fail_with;
static u32 version[3] = { 8, 7, 16 };
static int step(unsigned what)
{
 assert(count < 40);
 seq[count++] = what;
 return what == fail_at ? fail_with : 0;
}
static void setup_cmd(struct xl *x, u16 op, u16 ch) { memset(x->cmd, 0, 32); x->cmd[0] = (u8)op; x->cmd[2] = (u8)ch; }
static int command(struct xl *x, unsigned len, unsigned expected)
{
 (void)len; (void)expected;
 if (x->cmd[0] == 0x24) for (int i = 0; i < 3; i++) put_unaligned_le32(version[i], x->reply + 4 + 4 * i);
 return step(x->cmd[0] | (unsigned)x->cmd[2] << 16);
}
static int simple(struct xl *x, u16 op, u16 ch, unsigned len) { (void)len; setup_cmd(x, op, ch); return step(op | (unsigned)ch << 16); }
static int filter(struct xl *x, unsigned ch, bool on) { (void)x; assert(!on); return step(0x22 | ch << 16); }
static int read_piggy(struct xl *x, unsigned ch) { (void)x; return step(0x100 | ch << 16); }
static int read_identity(struct xl *x) { (void)x; return step(0x101); }
static int read_licenses(struct xl *x) { (void)x; return step(0x102); }
static int read_oem_licenses(struct xl *x) { (void)x; return step(0x103); }
static int quiesce(struct xl *x) { (void)x; return step(0x200); }
'''
setup_checks = r'''
#define CH1 0x10000
#define QUIESCE 0x200
static int run(struct xl *x, bool cold, bool first, unsigned at, int with)
{
 count = 0; fail_at = at; fail_with = with;
 return init_runtime(x, cold, first);
}
/* The steps of one setup: query, timer, version; with firmware found running the channel stop;
 * the two channel reports; in the probe identity and licenses; the rest and the channel setup. */
static bool sequence(bool cold, bool first)
{
 static const unsigned head[] = { 0x33, 0x2a, 0x24 };
 static const unsigned reports[] = { 0x100, 0x100 | CH1 };
 static const unsigned meta[] = { 0x101, 0x102, 0x103 };
 static const unsigned rest[] = { 0x05 | CH1, 0x31, 0x2a, 0x23, 0x22, 0x23 | CH1, 0x22 | CH1 };
 unsigned want[40], n = 0;
 memcpy(want + n, head, sizeof(head)); n += 3;
 if (!cold) want[n++] = QUIESCE;
 memcpy(want + n, reports, sizeof(reports)); n += 2;
 if (first) { memcpy(want + n, meta, sizeof(meta)); n += 3; }
 memcpy(want + n, rest, sizeof(rest)); n += 7;
 return count == n && !memcmp(seq, want, n * sizeof(*want));
}
int main(void) {
 static u8 cmd[512], reply[512];
 struct xl x = { .cmd = cmd, .reply = reply };
 /* Probe with firmware found running: channels stopped and queues emptied before the channel reports. */
 assert(run(&x, false, true, ~0u, 0) == 0 && sequence(false, true) && count == 16);
 assert(x.firmware[0] == 8 && x.firmware[1] == 7 && x.firmware[2] == 16);
 /* Probe with firmware started a moment ago: no channel stop. */
 assert(run(&x, true, true, ~0u, 0) == 0 && sequence(true, true) && count == 15);
 /* Recovery: identity and licenses are not read again. */
 assert(run(&x, false, false, ~0u, 0) == 0 && sequence(false, false) && count == 13);
 assert(run(&x, true, false, ~0u, 0) == 0 && sequence(true, false) && count == 12);
 /* A failing step ends the setup: the channel stop, a channel report, a refused command. */
 assert(run(&x, false, true, QUIESCE, -ETIMEDOUT) == -ETIMEDOUT && count == 4);
 assert(run(&x, false, true, 0x100 | CH1, -ETIMEDOUT) == -ETIMEDOUT && count == 6);
 assert(run(&x, false, false, 0x23, -EBADE) == -EBADE && count == 10);
 assert(run(&x, false, true, 0x23, -EBADE) == -EBADE && count == 13);
 assert(run(&x, true, true, 0x22 | CH1, -EBADE) == -EBADE && count == 15);
 assert(run(&x, true, true, 0x2a, -EBADE) == -EBADE && count == 2);
 assert(run(&x, true, true, 0x31, -EBADE) == -EBADE && count == 10);
 /* Another firmware version is not set up and no channel is touched. */
 version[2] = 17;
 assert(run(&x, false, true, ~0u, 0) == -EPROTO && count == 3);
 return 0;
}
'''
with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp)
    # The kernel builds without -Wsign-compare; the driver compares int lengths with unsigned ones.
    flags = ['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-Wno-sign-compare']
    for name, text in (('load', prefix + command + loading + checks), ('setup', setup_prefix + setup + setup_checks)):
        (path / f'{name}.c').write_text(text)
        subprocess.run(flags + [str(path / f'{name}.c'), '-o', str(path / name)], check=True)
        subprocess.run([str(path / name)], check=True)
print('PASS: firmware state, repeated query, image check, boot identity, download packets, start, '
      'reset after a missing answer, command results, runtime setup in the probe and in a recovery')
