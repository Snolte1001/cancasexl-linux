// SPDX-License-Identifier: GPL-2.0-only
/* CANcase XL USB experiments over Linux usbfs. Development tool, run as root.
 *
 * The kernel driver must not be bound to the device. Nothing is retried:
 * every step prints what the device answered.
 *
 *   usb_probe PORT state
 *   usb_probe PORT drain
 *   usb_probe PORT reset
 *   usb_probe PORT setconfig N
 *   usb_probe PORT stop
 *   usb_probe PORT tx CHANNEL BITRATE COUNT HOLD_MS [TXN[,TXN...]]
 *   usb_probe PORT boot IMAGE DOWNLOAD_CONFIG direct|cfg0
 *
 * PORT is the sysfs name of the USB device, 1-1.2 for example. The transmit
 * test ends when no receipt has arrived for HOLD_MS. TXN are the values of
 * bytes 2-3 of the transmit records, hexadecimal, used in turn. The
 * environment variable XL_STOP_ARG replaces the argument 9 of command 0x20
 * in the channel stop of the transmit test. XL_STOP_EXTRA adds steps the
 * vendor driver was seen to use in its channel stop: "1e" sends command 0x1e
 * after command 0x20, "0e" writes a record with tag 0x0e to the transmit
 * endpoint after the channel stop. Both: XL_STOP_EXTRA=1e,0e.
 * Build: cc -std=c11 -O2 -Wall -Wextra -o usb_probe usb_probe.c -lpthread
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/ioctl.h>
#include <linux/usbdevice_fs.h>

#define IMAGE_LENGTH 145738
#define RAM_BASE 0x15000
#define CHUNK 1265

static int fd = -1, claimed;
static const char *port;
static unsigned char reply[512];

static double now(void)
{
	struct timespec t;

	clock_gettime(CLOCK_MONOTONIC, &t);
	return t.tv_sec + t.tv_nsec / 1e9;
}
static unsigned le16(const unsigned char *p) { return p[0] | p[1] << 8; }
static uint32_t le32(const unsigned char *p) { return (uint32_t)le16(p) | ((uint32_t)le16(p + 2) << 16); }
static void put16(unsigned char *p, unsigned v) { p[0] = (unsigned char)v; p[1] = (unsigned char)(v >> 8); }
static void put32(unsigned char *p, uint32_t v) { put16(p, v & 0xffff); put16(p + 2, v >> 16); }
static void dump(const char *what, const unsigned char *p, int n)
{
	printf("  %s (%d bytes):", what, n);
	for (int i = 0; i < n && i < 32; i++)
		printf(" %02x", p[i]);
	printf("%s\n", n > 32 ? " ..." : "");
}

/* Value of a sysfs attribute of the device, -1 when it cannot be read. */
static int sysfs_int(const char *attr, int base)
{
	char path[256], buf[64];
	FILE *f;

	snprintf(path, sizeof(path), "/sys/bus/usb/devices/%s/%s", port, attr);
	f = fopen(path, "r");
	if (!f)
		return -1;
	if (!fgets(buf, sizeof(buf), f))
		buf[0] = 0;
	fclose(f);
	return (int)strtol(buf, NULL, base);
}

/* Open the device node of PORT. Waits up to five seconds: the address changes
 * when the device enumerates again. */
static void open_device(void)
{
	if (fd >= 0)
		close(fd);
	fd = -1;
	claimed = 0;
	for (int i = 0; i < 50; i++) {
		int bus = sysfs_int("busnum", 10), address = sysfs_int("devnum", 10);

		if (bus > 0 && address > 0 && sysfs_int("idVendor", 16) == 0x1248 &&
		    sysfs_int("idProduct", 16) == 0x1001) {
			char path[64];

			snprintf(path, sizeof(path), "/dev/bus/usb/%03d/%03d", bus, address);
			fd = open(path, O_RDWR | O_CLOEXEC);
			if (fd >= 0)
				return;
		}
		usleep(100000);
	}
	printf("no CANcase XL at %s\n", port);
	exit(1);
}

static int control(unsigned type, unsigned request, unsigned value, void *data, unsigned length)
{
	struct usbdevfs_ctrltransfer t = { .bRequestType = type, .bRequest = request, .wValue = value,
					   .wIndex = 0, .wLength = length, .timeout = 2000, .data = data };
	int n = ioctl(fd, USBDEVFS_CONTROL, &t);

	return n < 0 ? -errno : n;
}
static int bulk(unsigned ep, void *data, unsigned len, unsigned timeout)
{
	struct usbdevfs_bulktransfer t = { .ep = ep, .len = len, .timeout = timeout, .data = data };
	int n = ioctl(fd, USBDEVFS_BULK, &t);

	return n < 0 ? -errno : n;
}
static int claim(void)
{
	unsigned n = 0;

	if (claimed)
		return 0;
	if (ioctl(fd, USBDEVFS_CLAIMINTERFACE, &n)) {
		printf("  claim interface 0: %s\n", strerror(errno));
		return -errno;
	}
	claimed = 1;
	return 0;
}
static void release_interface(void)
{
	unsigned n = 0;

	if (claimed)
		ioctl(fd, USBDEVFS_RELEASEINTERFACE, &n);
	claimed = 0;
}

/* Write a command to EP 0x01 and read the reply from EP 0x81.
 * Returns the reply length or a negative errno; the reply stays in reply[]. */
static int command(const unsigned char *p, unsigned len)
{
	static unsigned char buf[1400];
	int n;

	memcpy(buf, p, len);
	n = bulk(1, buf, len, 2000);
	if (n != (int)len) {
		printf("  command 0x%02x: write returned %d\n", p[0], n);
		return n < 0 ? n : -EIO;
	}
	n = bulk(0x81, reply, sizeof(reply), 2000);
	if (n < 0)
		printf("  command 0x%02x: reply read: %s\n", p[0], strerror(-n));
	return n;
}
/* The plain acknowledge of this opcode with status 0 and the expected length. */
static int accepted(const unsigned char *p, int n, int expected)
{
	return n == expected && le16(reply) == (le16(p) | 0x80) && le16(reply + 2) == 0;
}
static int simple(unsigned op, unsigned channel, unsigned len)
{
	unsigned char p[32] = { 0 };
	int n;

	p[0] = (unsigned char)op;
	p[2] = (unsigned char)channel;
	n = command(p, len);
	if (accepted(p, n, 6))
		return 0;
	printf("  command 0x%02x channel %u not accepted\n", op, channel);
	if (n > 0)
		dump("reply", reply, n);
	return -1;
}

/* Opcode 0x33 tells the two firmware states apart. */
static const char *firmware_state(void)
{
	unsigned char p[2] = { 0x33, 0 };
	int n = command(p, 2);

	if (n == 6 && le16(reply) == 0xb3 && le16(reply + 2) == 0)
		return "runtime";
	if (n >= 13 && le16(reply) == 0xb3 && le16(reply + 2) == 0x40 && !memcmp(reply + 4, "bootcode:", 9)) {
		printf("  boot code text: %.*s\n", n - 4, reply + 4);
		return "bootcode";
	}
	if (n > 0)
		dump("reply to 0x33", reply, n);
	return n < 0 ? "no answer" : "unknown";
}

static const char *state(void)
{
	unsigned char device[18], config = 0xff;
	const char *firmware = "not asked";
	char path[256], driver[256];
	int n, active = sysfs_int("bConfigurationValue", 10);
	ssize_t len;

	printf("state of %s: bus %d address %d\n", port, sysfs_int("busnum", 10), sysfs_int("devnum", 10));
	printf("  kernel: bNumConfigurations=%d bConfigurationValue=%d\n",
	       sysfs_int("bNumConfigurations", 10), active);
	n = control(0x80, 6, 0x100, device, sizeof(device));
	if (n == sizeof(device))
		printf("  device: bNumConfigurations=%u bcdDevice=%04x\n", device[17], le16(device + 12));
	else
		printf("  device descriptor: %s\n", n < 0 ? strerror(-n) : "short");
	n = control(0x80, 8, 0, &config, 1);
	if (n == 1)
		printf("  device: GET_CONFIGURATION=%u\n", config);
	else
		printf("  GET_CONFIGURATION: %s\n", n < 0 ? strerror(-n) : "short");
	if (active == 1 || active == 2) {
		snprintf(path, sizeof(path), "/sys/bus/usb/devices/%s/%s:%d.0/driver", port, port, active);
		len = readlink(path, driver, sizeof(driver) - 1);
		if (len > 0) {
			driver[len] = 0;
			printf("  interface 0 is bound to %s; firmware not asked\n", strrchr(driver, '/') + 1);
		} else if (!claim()) {
			firmware = firmware_state();
			release_interface();
		}
	}
	printf("  firmware: %s\n", firmware);
	return firmware;
}

/* Read the event endpoint until it stays empty for 600 ms, ten seconds at most. */
static int drain_events(void)
{
	static unsigned char buf[4096];
	unsigned long transfers = 0, bytes = 0;
	unsigned empty = 0;
	double end = now() + 10;

	if (claim())
		return 1;
	while (empty < 3 && now() < end) {
		int n = bulk(0x82, buf, sizeof(buf), 200);

		if (n == -ETIMEDOUT) {
			empty++;
			continue;
		}
		if (n < 0) {
			printf("  event endpoint: %s\n", strerror(-n));
			break;
		}
		empty = 0;
		if (!transfers)
			dump("first transfer", buf, n);
		transfers++;
		bytes += (unsigned long)n;
	}
	printf("drain: %lu transfers, %lu bytes; the endpoint %s\n", transfers, bytes,
	       empty >= 3 ? "stayed empty for 600 ms" : "did not run empty");
	return 0;
}

static int setconfig(unsigned n)
{
	int ret;

	release_interface();
	ret = ioctl(fd, USBDEVFS_SETCONFIGURATION, &n) ? -errno : 0;
	printf("SET_CONFIGURATION %u: %s\n", n, ret ? strerror(-ret) : "ok");
	return ret;
}

static void reset_device(void)
{
	int before = sysfs_int("devnum", 10), after, ret;

	release_interface();
	ret = ioctl(fd, USBDEVFS_RESET, NULL) ? -errno : 0;
	printf("USBDEVFS_RESET: %s\n", ret ? strerror(-ret) : "ok");
	usleep(1500000);
	open_device();
	after = sysfs_int("devnum", 10);
	printf("address before %d, after %d: %s\n", before, after,
	       before == after ? "same device" : "enumerated again");
	state();
}

/* --- transmit queue experiment --- */
struct event { double t; unsigned char r[24]; };
static struct event *events;
static unsigned nevents, max_events, other_kept, layout_errors, overruns;
static unsigned long tags[256];
static volatile int stop_reader;
static volatile unsigned receipt_count;
static int reader_error;
#define MAX_EVENTS 400000

static void parse_events(const unsigned char *data, unsigned n, double t)
{
	unsigned pos = 0;

	while (pos < n) {
		unsigned count, used, remain = n - pos, span;

		if (remain < 4) { layout_errors++; return; }
		count = le32(data + pos);
		used = 4 + 24 * count;
		span = remain >= 512 ? 512 : used;
		if (count > 21 || used > span) { layout_errors++; return; }
		for (unsigned j = 0; j < count; j++) {
			const unsigned char *r = data + pos + 4 + 24 * j;
			int keep = r[0] == 1 || other_kept < 60;

			tags[r[0]]++;
			if (r[1] & 0x80)
				overruns++;
			if (r[0] == 1 && (r[15] & 1))
				receipt_count++;
			if (!keep || nevents >= max_events)
				continue;
			if (r[0] != 1)
				other_kept++;
			events[nevents].t = t;
			memcpy(events[nevents].r, r, 24);
			nevents++;
		}
		pos += span;
	}
}
/* usbfs drops the data of a transfer that ends by timeout. One packet per
 * read and a long timeout keep that away from the measurement. */
static void *reader(void *arg)
{
	static unsigned char data[512];

	(void)arg;
	while (!stop_reader) {
		int n = bulk(0x82, data, sizeof(data), 100);

		if (n == -ETIMEDOUT)
			continue;
		if (n < 0) { reader_error = n; break; }
		parse_events(data, (unsigned)n, now());
	}
	return NULL;
}
static void drain(void)
{
	static unsigned char data[512];

	for (int i = 0; i < 2000; i++) {
		int n = bulk(0x82, data, sizeof(data), 20);

		if (n < 0)
			return;
		parse_events(data, (unsigned)n, now());
		if (n == 4 && !le32(data))
			return;
	}
}
/* Stop both channels the way the driver did up to 0.2.0; XL_STOP_EXTRA=0e adds the
 * record that empties the transmit queue. A refusal is printed, not fatal. */
static int stop_channels(void)
{
	const char *extra = getenv("XL_STOP_EXTRA");
	int ret = 0;

	if (claim())
		return 1;
	if (strcmp(firmware_state(), "runtime")) {
		printf("stop: runtime firmware required\n");
		return 1;
	}
	for (unsigned ch = 0; ch < 2; ch++) {
		unsigned char f[267] = { 0x22, 0, 0, 0, 1, 0, 0, 0, 0, 1 }, s[8] = { 0x20 };
		int n;

		f[2] = s[2] = (unsigned char)ch;
		put32(s + 4, 9);
		n = command(s, sizeof(s));
		if (!accepted(s, n, 6)) {
			printf("  channel %u: command 0x20 not accepted\n", ch + 1);
			if (n > 0)
				dump("reply", reply, n);
			ret = 2;
		}
		if (simple(0x19, ch, 4))
			ret = 2;
		if (extra && strstr(extra, "0e")) {
			unsigned char r[24] = { 0x0e };

			r[1] = (unsigned char)ch;
			n = bulk(3 + ch, r, 24, 1000);
			printf("  channel %u: record 0x0e %s\n", ch + 1, n == 24 ? "written" : n < 0 ? strerror(-n) : "short");
		}
		n = command(f, sizeof(f));
		if (!accepted(f, n, 6)) {
			printf("  channel %u: filter reset not accepted\n", ch + 1);
			ret = 2;
		}
	}
	drain();
	printf("stop: both channels %s; records left in the device by tag:", ret ? "not cleanly stopped" : "stopped");
	for (unsigned i = 0; i < 256; i++)
		if (tags[i])
			printf(" tag %u: %lu;", i, tags[i]);
	printf("\n");
	release_interface();
	return ret;
}

static int compare_double(const void *a, const void *b)
{
	double x = *(const double *)a, y = *(const double *)b;

	return (x > y) - (x < y);
}
static uint64_t ticks(const unsigned char *r) { return (uint64_t)le32(r + 4) | ((uint64_t)le16(r + 8) << 32); }

static int tx_test(unsigned ch, unsigned bitrate, unsigned count, unsigned hold_ms,
		   const unsigned *txn, unsigned ntxn)
{
	unsigned tseg1 = bitrate >= 1000000 ? 5 : bitrate >= 800000 ? 7 : 13, tseg2 = 2;
	unsigned char f[267] = { 0x22, 0, 0, 0, 1, 0, 0, 0, 0, 1 }, t[24] = { 0x1d }, m[8] = { 0x1c }, s[8] = { 0x20 };
	unsigned sent = 0, receipts = 0, in_order = 0, missing = 0, slow = 0, shown = 0, written = 0, open_max = 0;
	double *durations = calloc(count, sizeof(*durations)), *done = calloc(count, sizeof(*done));
	double *sorted, t0, t_sent, first = 0, last = 0;
	uint64_t tick_first = 0, tick_last = 0;
	uint32_t expected = 0;
	const char *extra = getenv("XL_STOP_EXTRA");
	pthread_t thread;
	int n;

	events = calloc(MAX_EVENTS, sizeof(*events));
	if (!durations || !done || !events || claim())
		return 1;
	if (strcmp(firmware_state(), "runtime")) {
		printf("tx: runtime firmware required\n");
		return 1;
	}
	drain();
	nevents = other_kept = overruns = layout_errors = 0;
	max_events = MAX_EVENTS;
	memset(tags, 0, sizeof(tags));
	f[2] = t[2] = m[2] = s[2] = (unsigned char)ch;
	memset(f + 10, 0xff, 256);
	put32(t + 4, bitrate); put32(t + 8, tseg1); put32(t + 12, tseg2); put32(t + 16, 1); put32(t + 20, 1);
	put32(m + 4, 1);
	put32(s + 4, 9);
	if (simple(0x23, ch, 12))
		return 1;
	if (!accepted(f, command(f, sizeof(f)), 6) || !accepted(t, command(t, sizeof(t)), 6) ||
	    !accepted(m, command(m, sizeof(m)), 6) || simple(0x18, ch, 4)) {
		printf("tx: channel start not accepted\n");
		return 1;
	}
	printf("tx: channel %u started at %u bit/s (TSEG1 %u, TSEG2 %u), %u frames\n", ch + 1, bitrate, tseg1, tseg2, count);
	pthread_create(&thread, NULL, reader, NULL);
	t0 = now();
	for (sent = 0; sent < count; sent++) {
		unsigned char r[24] = { 1 };
		double a;

		r[1] = (unsigned char)ch;
		put16(r + 2, txn[sent % ntxn]);
		put32(r + 10, 0x100 + (sent & 0x3ff));
		r[14] = 8;
		r[15] = 1;
		put32(r + 16, sent);
		put32(r + 20, ~sent);
		a = now();
		n = bulk(3 + ch, r, 24, 1000);
		done[sent] = now();
		durations[sent] = done[sent] - a;
		if (durations[sent] > 0.002 && slow++ < 10)
			printf("  write %u took %.2f ms\n", sent, durations[sent] * 1e3);
		if (n != 24) {
			printf("  write %u returned %d (%s) after %.1f ms: stopped sending\n", sent, n,
			       n < 0 ? strerror(-n) : "short", durations[sent] * 1e3);
			break;
		}
	}
	t_sent = now() - t0;
	printf("  writes accepted: %u of %u in %.1f ms, %u slower than 2 ms\n", sent, count, t_sent * 1e3, slow);
	if (sent) {
		sorted = malloc(sent * sizeof(*sorted));
		memcpy(sorted, durations, sent * sizeof(*sorted));
		qsort(sorted, sent, sizeof(*sorted), compare_double);
		printf("  write duration: min %.0f us, median %.0f us, max %.0f us\n",
		       sorted[0] * 1e6, sorted[sent / 2] * 1e6, sorted[sent - 1] * 1e6);
		free(sorted);
	}
	fflush(stdout);
	/* Wait until no receipt has arrived for hold_ms, at most 60 s. */
	{
		unsigned seen = receipt_count;
		double changed = now(), limit = changed + 60;

		while (now() - changed < hold_ms / 1e3 && now() < limit) {
			usleep(5000);
			if (receipt_count != seen) {
				seen = receipt_count;
				changed = now();
			}
		}
	}
	stop_reader = 1;
	pthread_join(thread, NULL);
	if (reader_error)
		printf("  event read failed: %s\n", strerror(-reader_error));
	/* XL_STOP_ARG replaces the argument 9 of command 0x20 in this stop. */
	if (getenv("XL_STOP_ARG")) {
		put32(s + 4, (uint32_t)strtoul(getenv("XL_STOP_ARG"), NULL, 0));
		printf("  channel stop with command 0x20 argument 0x%x\n", le32(s + 4));
	}
	n = command(s, sizeof(s));
	if (!accepted(s, n, 6)) {
		printf("  command 0x20 not accepted\n");
		if (n > 0)
			dump("reply", reply, n);
	}
	if (extra && strstr(extra, "1e")) {
		unsigned char e[14] = { 0x1e };

		n = command(e, sizeof(e));
		printf("  command 0x1e: %s\n", accepted(e, n, 6) ? "accepted" : "not accepted");
	}
	if (simple(0x19, ch, 4))
		printf("  channel stop not accepted\n");
	if (extra && strstr(extra, "0e")) {
		unsigned char r[24] = { 0x0e };
		double a = now();

		r[1] = (unsigned char)ch;
		n = bulk(3 + ch, r, 24, 1000);
		printf("  record 0x0e: %s after %.1f ms\n", n == 24 ? "written" : n < 0 ? strerror(-n) : "short",
		       (now() - a) * 1e3);
	}
	memset(f + 10, 0, 256);
	if (!accepted(f, command(f, sizeof(f)), 6))
		printf("  filter reset not accepted\n");
	drain();
	for (unsigned i = 0; i < nevents; i++) {
		const unsigned char *r = events[i].r;
		uint32_t index;

		if (r[0] != 1 || !(r[15] & 1) || (r[1] & 0x7f) != ch)
			continue;
		index = le32(r + 16);
		if (!receipts) { first = events[i].t; tick_first = ticks(r); }
		last = events[i].t;
		tick_last = ticks(r);
		/* Frames written but not yet confirmed when this receipt was read. */
		while (written < sent && done[written] <= events[i].t)
			written++;
		if (written > receipts && written - receipts > open_max)
			open_max = written - receipts;
		receipts++;
		if (index == expected) {
			in_order++;
		} else if (missing++ < 10) {
			printf("  receipt %u: expected frame %u, got frame %u\n", receipts - 1, expected, index);
		}
		expected = index + 1;
		if (shown++ < 8 || txn[index % ntxn] != 0x0106)
			printf("  receipt for frame %u: bytes 2-3 = %04x (sent %04x), flags %02x, id %03x, dlc %u\n",
			       index, le16(r + 2), txn[index % ntxn], r[15], le32(r + 10), r[14]);
	}
	printf("  receipts: %u of %u sent, %u in order, at most %u frames written and unconfirmed\n",
	       receipts, sent, in_order, open_max);
	if (receipts > 1) {
		double device = (double)(tick_last - tick_first) / 16e6;

		printf("  first receipt %.2f ms after the first write, last %.2f ms\n", (first - t0) * 1e3, (last - t0) * 1e3);
		printf("  rate by device time stamps: %.0f frames/s over %.1f ms\n", (receipts - 1) / device, device * 1e3);
	}
	printf("  records by tag:");
	for (unsigned i = 0; i < 256; i++)
		if (tags[i])
			printf(" tag %u: %lu;", i, tags[i]);
	printf(" overrun flags: %u; layout errors: %u\n", overruns, layout_errors);
	shown = 0;
	for (unsigned i = 0; i < nevents && shown < 12; i++) {
		const unsigned char *r = events[i].r;

		if (r[0] == 1 && (r[15] & 1))
			continue;
		printf("  %8.2f ms", (events[i].t - t0) * 1e3);
		dump("record", r, 24);
		shown++;
	}
	release_interface();
	return receipts == sent && in_order == receipts ? 0 : 2;
}

/* --- boot download experiment --- */
static int boot_test(const char *image_path, unsigned download_config, int via_config0)
{
	static unsigned char image[IMAGE_LENGTH + 1], packet[1400];
	unsigned char boot[60] = { 0x41 }, version[24] = { 0x24 };
	FILE *f = fopen(image_path, "rb");
	const char *firmware;
	size_t size;
	int n;

	if (!f) {
		printf("boot: cannot open %s\n", image_path);
		return 1;
	}
	size = fread(image, 1, sizeof(image), f);
	fclose(f);
	if (size != IMAGE_LENGTH) {
		printf("boot: image length %zu, expected %u\n", size, IMAGE_LENGTH);
		return 1;
	}
	if (sysfs_int("bConfigurationValue", 10) != (int)download_config && setconfig(download_config))
		return 1;
	if (claim())
		return 1;
	n = command(boot, sizeof(boot));
	if (n > 0)
		dump("boot identity", reply, n > 16 ? 16 : n);
	if (n != 60 || le16(reply) != 0xc1 || le16(reply + 2)) {
		printf("boot: no boot loader identity in configuration %u\n", download_config);
		return 1;
	}
	for (unsigned off = 0; off < IMAGE_LENGTH; off += CHUNK) {
		unsigned len = IMAGE_LENGTH - off > CHUNK ? CHUNK : IMAGE_LENGTH - off;

		memset(packet, 0, sizeof(packet));
		packet[0] = 0x40;
		packet[2] = off + len == IMAGE_LENGTH;
		put32(packet + 6, RAM_BASE + off);
		put32(packet + 10, len);
		memcpy(packet + 14, image + off, len);
		n = command(packet, 15 + len);
		if (!accepted(packet, n, 6)) {
			printf("boot: download not accepted at offset %u\n", off);
			if (n > 0)
				dump("reply", reply, n);
			return 1;
		}
	}
	printf("boot: download accepted in configuration %u\n", download_config);
	if (via_config0) {
		if (setconfig(0))
			return 1;
	} else {
		release_interface();
	}
	n = control(0x40, 1, 1, NULL, 0);
	printf("boot: start request in configuration %u: %s\n", via_config0 ? 0 : download_config,
	       n < 0 ? strerror(-n) : "ok");
	usleep(100000);
	if (setconfig(2)) {
		state();
		return 1;
	}
	firmware = state();
	if (strcmp(firmware, "runtime"))
		return 2;
	if (claim() || simple(0x2a, 0, 8))
		return 2;
	n = command(version, sizeof(version));
	if (!accepted(version, n, 24))
		return 2;
	printf("boot: runtime firmware %u.%u.%u answers in configuration 2\n",
	       le32(reply + 4), le32(reply + 8), le32(reply + 12));
	release_interface();
	return 0;
}

int main(int argc, char **argv)
{
	int ret = 0;

	setvbuf(stdout, NULL, _IOLBF, 0);
	if (argc < 3)
		goto usage;
	port = argv[1];
	open_device();
	if (!strcmp(argv[2], "state") && argc == 3) {
		state();
	} else if (!strcmp(argv[2], "drain") && argc == 3) {
		ret = drain_events();
	} else if (!strcmp(argv[2], "reset") && argc == 3) {
		reset_device();
	} else if (!strcmp(argv[2], "setconfig") && argc == 4) {
		ret = setconfig((unsigned)atoi(argv[3])) ? 1 : 0;
		state();
	} else if (!strcmp(argv[2], "stop") && argc == 3) {
		ret = stop_channels();
	} else if (!strcmp(argv[2], "tx") && (argc == 7 || argc == 8)) {
		unsigned txn[64] = { 0x0106 }, ntxn = 1;

		if (argc == 8) {
			char *p = argv[7];

			for (ntxn = 0; ntxn < 64 && *p; ntxn++) {
				txn[ntxn] = (unsigned)strtoul(p, &p, 16);
				if (*p == ',')
					p++;
			}
		}
		ret = tx_test((unsigned)atoi(argv[3]), (unsigned)atoi(argv[4]), (unsigned)atoi(argv[5]),
			      (unsigned)atoi(argv[6]), txn, ntxn);
	} else if (!strcmp(argv[2], "boot") && argc == 6) {
		ret = boot_test(argv[3], (unsigned)atoi(argv[4]), !strcmp(argv[5], "cfg0"));
	} else {
		goto usage;
	}
	release_interface();
	close(fd);
	return ret;
usage:
	fprintf(stderr, "usage: usb_probe PORT state | drain | reset | setconfig N | stop |\n"
			"       tx CHANNEL BITRATE COUNT HOLD_MS [TXN[,TXN...]] | boot IMAGE DOWNLOAD_CONFIG direct|cfg0\n");
	return 64;
}
