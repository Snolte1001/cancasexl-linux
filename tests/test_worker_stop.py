#!/usr/bin/env python3
"""Compile the actual worker thread against a synthetic kthread stub.

After a fault that is given up (or with a dead device) the worker must not
return on its own: xl_disconnect() always calls kthread_stop(), and stopping a
kthread that already exited is a use-after-free (NULL dereference in
kthread_stop).

A fault with a recovery pending: the worker waits for its time and for the end
of a USB reset from outside, then calls recover_device() with io held.

A running channel: the worker watches the transmit ring (failed transmit URB,
receipt of the oldest open frame, a receipt that did not fit) and polls
without a pause while frames are open.
"""
from pathlib import Path
import subprocess
import tempfile

source = (Path(__file__).resolve().parents[1] / 'kernel/cancasexl.c').read_text()
function = source[source.index('static int worker('):source.index('static int xl_open(')]
# The fault injection of development builds is compiled out, as in the installed module.
marker = '#else /* no fault injection */'
hooks = source[source.index(marker) + len(marker):source.index('#endif /* XL_TEST */')]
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
 bool active, closing, pending_can_error, tx_resync;
 unsigned long deadline; int txlock;
 unsigned int tx_head, tx_tail; int tx_status;
};
struct xl {
 int io; bool dead, fault, ready, recover, reset_pending;
 unsigned long recover_at; unsigned int recover_attempts;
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
/* Time passes while the worker sleeps: 10 ms per tick. */
static void msleep(unsigned int ms) { assert(locked == 0); jiffies += ms / 10; if (++polls > 1000) stop_requested = true; }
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
static int ticks, arms, restarts, receives, faults, fault_code, tick_result, restart_result, receive_result, recoveries;
static const char *restart_reason;
static bool restart_timeout;
static struct xl_chan *misfit; /* a receipt in the next transfer does not fit its frame */
static bool misfit_halts; /* and an error record after it stops that channel */
static int diagnostic_tick(struct xl_chan *c) { (void)c; assert(traffic && locked == 1); ticks++; return tick_result; }
/* A restarted channel has an empty ring. */
static int restart_channel(struct xl_chan *c, const char *why, bool timeout)
{
 assert(traffic && locked == 1 && c->active && !c->closing);
 restarts++; restart_reason = why; restart_timeout = timeout;
 c->tx_resync = false;
 if (!restart_result) c->tx_head = c->tx_tail = 0;
 return restart_result;
}
static void diagnostic_arm(struct xl_chan *c) { (void)c; arms++; }
static int receive(struct xl *x, unsigned int t)
{
 assert(traffic && locked == 1 && t == 1 && !x->fault);
 receives++;
 if (misfit) { misfit->tx_resync = true; if (misfit_halts) misfit->active = false; }
 return receive_result;
}
static void fault_device(struct xl *x, int err) { assert(locked == 1); faults++; fault_code = err; x->fault = true; }
/* A successful recovery ends the fault. */
static void recover_device(struct xl *x)
{
 assert(locked == 1 && x->fault && x->recover && !x->reset_pending && time_after_eq(jiffies, x->recover_at));
 recoveries++; x->fault = false; x->recover = false;
}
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
 ticks = arms = restarts = receives = faults = fault_code = sleeps = spins = 0;
 restart_reason = NULL;
 assert(worker(&x) == 0 && locked == 0 && sleeps + spins == 1 && !schedules);
}
int main(void) {
 /* A fault that was given up: waited for kthread_stop(), did not exit early, nothing tried. */
 x.fault = true; reset();
 assert(worker(&x) == 0);
 assert(schedules == stop_after && !recoveries);
 assert(state == TASK_RUNNING && locked == 0);
 x.fault = false; x.dead = true; reset();
 assert(worker(&x) == 0 && schedules == stop_after && state == TASK_RUNNING && locked == 0);
 /* A dead device is not recovered either. */
 x.fault = x.recover = true; reset();
 assert(worker(&x) == 0 && schedules == stop_after && !recoveries);
 x.fault = x.recover = false;
 x.dead = false; x.ready = false; reset(); /* not ready: polls until stopped, no sleep in schedule() */
 assert(worker(&x) == 0 && schedules == 0 && polls > 1000 && locked == 0);
 assert(!sleeps && !spins);
 /* A fault before the probe is through waits for it. */
 x.fault = x.recover = true; reset();
 assert(worker(&x) == 0 && polls > 1000 && !recoveries && !schedules);

 x.ready = true; traffic = true; jiffies = 1000;
 /* Recovery pending: the device is left alone until the time has come, then one call with io
  * held. The round after it works with the device again. */
 x.recover_at = jiffies + 25; reset();
 assert(worker(&x) == 0 && recoveries == 1 && polls == 13 && receives == 1 && sleeps == 1 && !x.fault && locked == 0);
 assert(time_after_eq(jiffies, x.recover_at) && !schedules && !faults);
 /* A USB reset from outside is under way: the recovery waits for its end, however long. */
 x.fault = x.recover = x.reset_pending = true; x.recover_at = jiffies; reset(); recoveries = receives = 0;
 assert(worker(&x) == 0 && polls > 1000 && !recoveries && !receives && !schedules && locked == 0);
 x.reset_pending = false; reset();
 assert(worker(&x) == 0 && recoveries == 1 && !polls && receives == 1);

 jiffies = 1000;
 /* No running channel, nothing received: pause. */
 one_round();
 assert(!ticks && receives == 1 && sleeps == 1 && !faults);
 /* A running channel without open frames: pause as well. */
 c0.active = true;
 one_round();
 assert(ticks == 1 && !arms && !restarts && receives == 1 && sleeps == 1);
 /* Something was received: the next transfer follows at once. */
 receive_result = 1;
 one_round();
 assert(spins == 1 && !faults);
 receive_result = 0;
 /* Open frames: their receipts are on the way, no pause. */
 c0.tx_head = 5; c0.tx_tail = 2; c0.deadline = jiffies + 5 * HZ;
 one_round();
 assert(arms == 1 && !restarts && receives == 1 && spins == 1 && c0.active);
 /* The counters run free: wrapped around, still three open frames. */
 c0.tx_head = 1; c0.tx_tail = (unsigned int)-2;
 one_round();
 assert(arms == 1 && !restarts && spins == 1);
 c0.tx_head = 5; c0.tx_tail = 2;
 /* The controller reported a transmit error for the oldest frame: it keeps
  * trying, the worker pauses and the deadline does not apply. */
 c0.pending_can_error = true; jiffies = c0.deadline + 1;
 one_round();
 assert(arms == 1 && !restarts && sleeps == 1 && c0.active);
 /* The restrictive policy applies the deadline also then. */
 isolate_can_errors = true;
 one_round();
 assert(restarts == 1 && restart_timeout && !faults);
 isolate_can_errors = false; c0.pending_can_error = false;
 c0.tx_head = 5; c0.tx_tail = 2;
 /* One tick before the deadline: nothing. At the deadline: the channel is restarted,
  * the other channel and the receive path go on. */
 jiffies = c0.deadline - 1;
 one_round();
 assert(!restarts && spins == 1);
 jiffies = c0.deadline; c1.active = true;
 one_round();
 assert(restarts == 1 && !strcmp(restart_reason, "TX receipt timeout") && restart_timeout && c0.active && !faults);
 assert(ticks == 2 && receives == 1 && sleeps == 1);
 /* The restart failed: device fault with that status, nothing is received. */
 c0.tx_head = 5; c0.tx_tail = 2; restart_result = -EPIPE;
 one_round();
 assert(restarts == 1 && faults == 1 && fault_code == -EPIPE && !receives && ticks == 1 && x.fault);
 x.fault = false; restart_result = 0; jiffies = c0.deadline - 1;
 /* A receipt did not fit its frame: record() went on with the transfer, the channel is
  * restarted after it, in the same round. */
 misfit = &c0;
 one_round();
 assert(receives == 1 && restarts == 1 && !strcmp(restart_reason, "TX receipt rejected") && !restart_timeout);
 assert(!c0.tx_resync && !faults && c0.active);
 /* The same transfer stopped that channel: the mark is dropped, nothing is restarted. */
 c0.tx_head = 5; c0.tx_tail = 2; misfit_halts = true;
 one_round();
 assert(!restarts && !c0.tx_resync && !c0.active && !faults);
 c0.active = true; misfit_halts = false;
 /* The channel is being taken down: the same. */
 c0.closing = true;
 one_round();
 assert(!restarts && !c0.tx_resync && !faults);
 c0.closing = false;
 /* A receive error after the misfit: device fault, no restart before it. */
 receive_result = -EPROTO;
 one_round();
 assert(!restarts && faults == 1 && fault_code == -EPROTO && x.fault);
 x.fault = false; receive_result = 0; c0.tx_resync = false;
 /* That restart failed: device fault with its status. */
 restart_result = -ETIMEDOUT;
 one_round();
 assert(restarts == 1 && faults == 1 && fault_code == -ETIMEDOUT && receives == 1);
 x.fault = false; restart_result = 0; misfit = NULL;
 /* A stopping channel is left alone, also with open frames. */
 c0.tx_head = 5; c0.tx_tail = 2;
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
    (p / 'test.c').write_text(prefix + hooks + function + checks)
    subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', str(p / 'test.c'), '-o', str(p / 'test')],
                   check=True)
    subprocess.run([str(p / 'test')], check=True)
print('PASS: worker waits for kthread_stop after a fault that was given up or a dead device; recovery at its time '
      'and after a USB reset from outside; transmit supervision: failed URB, receipt deadline, receipt that did '
      'not fit, polling with open frames')
