"""Exercise the actual restart callback with synthetic USB/lifecycle outcomes."""
from pathlib import Path
import subprocess
import tempfile
source = (Path(__file__).resolve().parents[1] / 'kernel/cancasexl.c').read_text()
callback = source[source.index('static int xl_set_mode('):source.index('static int xl_stop(')]
refused = source[source.index('/* io held. The firmware refused'):source.index('/* A channel-local CAN/status')]
prefix = r'''
#include <assert.h>
#include <stdbool.h>
#include <errno.h>
#include <linux/can/netlink.h>
enum can_mode { CAN_MODE_STOP, CAN_MODE_START };
struct xl { bool dead, fault; int io; };
struct xl_chan { struct xl *xl; bool closing, bec_valid, pending_can_error,
 diagnostic_armed, active, tx_resync; int berr_lock; unsigned index, tx_restarts;
 struct { enum can_state state; } can; };
struct net_device { struct xl_chan *priv; bool running; };
#define netdev_priv(n) ((n)->priv)
#define netif_running(n) ((n)->running)
#define mutex_lock(x) ((void)(x))
#define mutex_unlock(x) ((void)(x))
#define spin_lock_irq(x) ((void)(x))
#define spin_unlock_irq(x) ((void)(x))
#define dev_info(...) ((void)0)
static int drains, starts, stops, wakes, faults, opened, drain_result, start_result, stop_result;
static int drain(struct xl *x) { (void)x; drains++; return drain_result; }
static int start_hw(struct xl_chan *c) { (void)c; starts++; return start_result; }
/* A channel whose start was refused has taken no frame: no flush record. */
static int stop_channel(struct xl_chan *c, bool flush) { (void)c; assert(!flush); stops++; return stop_result; }
/* The transmit ring opens after the start and before the queue runs. */
static void open_tx(struct xl_chan *c) { assert(c->active && starts == opened + 1 && wakes == opened); opened++; }
static void fault_device(struct xl *x,int r) { (void)r; faults++; x->fault=true; }
static void netif_wake_queue(struct net_device *n) { (void)n; wakes++; }
'''
checks = r'''
int main(void) {
 struct xl x={0}; struct xl_chan c={.xl=&x};
 struct net_device n={.priv=&c,.running=true};
 c.can.state=CAN_STATE_BUS_OFF;
 assert(xl_set_mode(&n,CAN_MODE_STOP)==-EOPNOTSUPP && drains==0);
 c.closing=true;
 assert(xl_set_mode(&n,CAN_MODE_START)==-EBUSY && drains==0);
 c.closing=false; n.running=false;
 assert(xl_set_mode(&n,CAN_MODE_START)==-EBUSY && drains==0);
 n.running=true; x.dead=true;
 assert(xl_set_mode(&n,CAN_MODE_START)==-ENODEV && drains==0);
 x.dead=false; x.fault=true;
 assert(xl_set_mode(&n,CAN_MODE_START)==-ENODEV && drains==0);
 x.fault=false;
 /* The restart begins a new count of channel restarts. */
 c.tx_restarts=3; c.tx_resync=true;
 assert(xl_set_mode(&n,CAN_MODE_START)==0);
 assert(c.active && c.can.state==CAN_STATE_ERROR_ACTIVE && wakes==1);
 assert(!c.tx_restarts && !c.tx_resync);
 assert(drains==1 && starts==1 && faults==0 && !c.bec_valid && opened==1);
 assert(xl_set_mode(&n,CAN_MODE_START)==-EBUSY && starts==1);
 c.active=false; c.can.state=CAN_STATE_BUS_OFF; drain_result=-EIO;
 assert(xl_set_mode(&n,CAN_MODE_START)==-EIO && starts==1 && faults==1);
 assert(!c.active && wakes==1);
 x.fault=false; drain_result=0; start_result=-ETIMEDOUT;
 assert(xl_set_mode(&n,CAN_MODE_START)==-ETIMEDOUT && faults==2);
 assert(!c.active && wakes==1 && stops==0);
 /* A setting refused by the firmware: channel stopped again, device not faulted. */
 x.fault=false; start_result=-EBADE;
 assert(xl_set_mode(&n,CAN_MODE_START)==-EINVAL && faults==2 && stops==1 && !x.fault);
 assert(!c.active && wakes==1 && c.can.state==CAN_STATE_BUS_OFF);
 stop_result=-EBADE;
 assert(xl_set_mode(&n,CAN_MODE_START)==-EINVAL && faults==2 && stops==2 && !x.fault);
 /* Only a USB error while stopping faults the device. */
 stop_result=-EIO;
 assert(xl_set_mode(&n,CAN_MODE_START)==-EINVAL && faults==3 && stops==3 && x.fault);
 /* No failed restart opened the transmit ring. */
 assert(opened==1 && wakes==1);
 return 0;
}
'''
with tempfile.TemporaryDirectory() as tmp:
    p=Path(tmp)
    (p/'test.c').write_text(prefix+refused+callback+checks)
    subprocess.run(['cc','-std=c11','-Wall','-Wextra','-Werror',str(p/'test.c'),'-o',str(p/'test')],check=True)
    subprocess.run([str(p/'test')],check=True)
print('PASS: restart callback, shutdown/disconnect guards, refused setting and USB failure propagation')
