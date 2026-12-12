#!/usr/bin/env python3
"""Compile the actual worker thread against a synthetic kthread stub.

After a transport fault (or a dead device) the worker must not return on its
own: xl_disconnect() always calls kthread_stop(), and stopping a kthread that
already exited is a use-after-free (NULL dereference in kthread_stop).

A running channel: the worker watches the transmit ring (failed transmit URB,
receipt of the oldest open frame) and polls without a pause while frames are open.
"""
from pathlib import Path
import subprocess
import tempfile

source = (Path(__file__).resolve().parents[1] / 'kernel/cancasexl.c').read_text()
function = source[source.index('static int worker('):source.index('static int xl_open(')]
prefix = r'''
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#include <assert.h>
#include <errno.h>
#define HZ 100
#define TASK_RUNNING 0
#define TASK_INTERRUPTIBLE 1
struct xl_chan {
 bool active, closing, pending_can_error;
 unsigned long deadline; int txlock;
 unsigned int tx_head, tx_tail; int tx_status;
};
struct xl {
 int io; bool dead, fault, ready;
 struct xl_chan *net[2]; void *usb;
};
static unsigned long jiffies;
static bool isolate_can_errors;
static bool stop_requested;
static int locked, schedules, state = TASK_RUNNING, stop_after = 3, polls;
static bool kthread_should_stop(void) { return stop_requested; }
static __attribute__((unused)) void set_current_state(int s) { state = s; }
static __attribute__((unused)) void __set_current_state(int s) { state = s; }
static __attribute__((unused)) void schedule(void) {
 assert(state == TASK_INTERRUPTIBLE && locked == 0);
 if (++schedules >= stop_after) stop_requested = true; /* kthread_stop() wakes the thread */
}
static void mutex_lock(int *m) { assert(*m == 0); *m = 1; locked++; }
static void mutex_unlock(int *m) { assert(*m == 1); *m = 0; locked--; }
static void msleep(unsigned int ms) { (void)ms; if (++polls > 1000) stop_requested = true; }
/* One round of the worker ends in a pause or in cond_resched(); the test stops it there. */
static int sleeps, spins;
static void usleep_range(unsigned long a, unsigned long b) { (void)a; (void)b; assert(locked == 0); sleeps++; stop_requested = true; }
static void cond_resched(void) { assert(locked == 0); spins++; stop_requested = true; }
#define netdev_priv(n) (n)
#define READ_ONCE(v) (v)
#define spin_lock_bh(l) ((void)(l))
#define spin_unlock_bh(l) ((void)(l))
#define time_after_eq(a, b) ((long)((a) - (b)) >= 0)
#define dev_err(...) ((void)0)
static bool traffic; /* the device may be used */
static int ticks, arms, halts, receives, faults, fault_code, tick_result, halt_result, receive_result;
static const char *halt_reason;
static int diagnostic_tick(struct xl_chan *c) { (void)c; assert(traffic && locked == 1); ticks++; return tick_result; }
static int halt_channel(struct xl_chan *c, const char *why)
{
 assert(traffic && locked == 1);
 halts++; halt_reason = why;
 if (!halt_result) c->active = false;
 return halt_result;
}
static void diagnostic_arm(struct xl_chan *c) { (void)c; arms++; }
static int receive(struct xl *x, unsigned int t) { (void)x; assert(traffic && locked == 1 && t == 1); receives++; return receive_result; }
static void fault_device(struct xl *x, int err) { assert(locked == 1); faults++; fault_code = err; x->fault = true; }
static unsigned int tx_open_frames(struct xl_chan *c) { return c->tx_head - c->tx_tail; }
'''
checks = r'''
static struct xl_chan c0, c1;
static struct xl x = { .ready = true, .net = { &c0, &c1 } };
static void reset(void) { stop_requested = false; schedules = 0; polls = 0; state = TASK_RUNNING; }
/* One round with a usable device. */
static void one_round(void)
{
 reset();
 ticks = arms = halts = receives = faults = fault_code = sleeps = spins = 0;
 halt_reason = NULL;
 assert(worker(&x) == 0 && locked == 0 && sleeps + spins == 1 && !schedules);
}
int main(void) {
 x.fault = true; reset();
 assert(worker(&x) == 0);
 assert(schedules == stop_after);      /* waited for kthread_stop(), did not exit early */
 assert(state == TASK_RUNNING && locked == 0);
 x.fault = false; x.dead = true; reset();
 assert(worker(&x) == 0 && schedules == stop_after && state == TASK_RUNNING && locked == 0);
 x.dead = false; x.ready = false; reset(); /* not ready: polls until stopped, no sleep in schedule() */
 assert(worker(&x) == 0 && schedules == 0 && polls > 1000 && locked == 0);
 assert(!sleeps && !spins);

 x.ready = true; traffic = true; jiffies = 1000;
 /* No running channel, nothing received: pause. */
 one_round();
 assert(!ticks && receives == 1 && sleeps == 1 && !faults);
 /* A running channel without open frames: pause as well. */
 c0.active = true;
 one_round();
 assert(ticks == 1 && !arms && !halts && receives == 1 && sleeps == 1);
 /* Something was received: the next transfer follows at once. */
 receive_result = 1;
 one_round();
 assert(spins == 1 && !faults);
 receive_result = 0;
 /* Open frames: their receipts are on the way, no pause. */
 c0.tx_head = 5; c0.tx_tail = 2; c0.deadline = jiffies + 5 * HZ;
 one_round();
 assert(arms == 1 && !halts && receives == 1 && spins == 1 && c0.active);
 /* The counters run free: wrapped around, still three open frames. */
 c0.tx_head = 1; c0.tx_tail = (unsigned int)-2;
 one_round();
 assert(arms == 1 && !halts && spins == 1);
 c0.tx_head = 5; c0.tx_tail = 2;
 /* The controller reported a transmit error for the oldest frame: it keeps
  * trying, the worker pauses and the deadline does not apply. */
 c0.pending_can_error = true; jiffies = c0.deadline + 1;
 one_round();
 assert(arms == 1 && !halts && sleeps == 1 && c0.active);
 /* The restrictive policy ends the channel also then. */
 isolate_can_errors = true;
 one_round();
 assert(halts == 1 && !c0.active && !faults);
 isolate_can_errors = false; c0.active = true; c0.pending_can_error = false;
 /* One tick before the deadline: nothing. At the deadline: the channel stops,
  * the other channel and the receive path go on. */
 jiffies = c0.deadline - 1;
 one_round();
 assert(!halts && spins == 1);
 jiffies = c0.deadline; c1.active = true;
 one_round();
 assert(halts == 1 && !strcmp(halt_reason, "TX receipt timeout") && !c0.active && !faults);
 assert(ticks == 2 && receives == 1 && sleeps == 1);
 /* The stop of the channel failed: device fault with that status, nothing is received. */
 c0.active = true; halt_result = -EPIPE;
 one_round();
 assert(halts == 1 && faults == 1 && fault_code == -EPIPE && !receives && ticks == 1 && x.fault);
 x.fault = false; halt_result = 0; jiffies = c0.deadline - 1;
 /* A stopping channel is left alone, also with open frames. */
 c0.closing = true; c0.tx_status = -EPROTO;
 one_round();
 assert(ticks == 1 && !arms && !faults && sleeps == 1);
 c0.closing = false;
 /* A transmit URB failed: device fault with its status. */
 one_round();
 assert(faults == 1 && fault_code == -EPROTO && !receives && !arms && ticks == 1 && x.fault);
 x.fault = false; c0.tx_status = 0;
 /* The second channel is watched in the same way. */
 c0.active = false; c1.tx_head = 1; c1.deadline = jiffies + 5 * HZ;
 one_round();
 assert(ticks == 1 && arms == 1 && spins == 1);
 c1.tx_status = -ETIMEDOUT;
 one_round();
 assert(faults == 1 && fault_code == -ETIMEDOUT && x.fault);
 x.fault = false; c1.tx_status = 0; c1.tx_head = 0;
 /* The diagnostic window ended the channel, or its stop failed. */
 tick_result = -EIO;
 one_round();
 assert(faults == 1 && fault_code == -EIO && !receives);
 x.fault = false; tick_result = 0;
 /* A receive error faults the device. */
 receive_result = -EOVERFLOW;
 one_round();
 assert(faults == 1 && fault_code == -EOVERFLOW && receives == 1 && x.fault);
 return 0;
}
'''
with tempfile.TemporaryDirectory() as tmp:
    p = Path(tmp)
    (p / 'test.c').write_text(prefix + function + checks)
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', str(p / 'test.c'), '-o', str(p / 'test')],
                   check=True)
    subprocess.run([str(p / 'test')], check=True)
print('PASS: worker waits for kthread_stop after a transport fault or a dead device; '
      'transmit supervision: failed URB, receipt deadline, polling with open frames')
