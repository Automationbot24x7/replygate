/*
 * Brake-by-wire demo for reply-path checking on QNX 8.0 (native message passing, SCHED_FIFO).
 * One source, roles picked by argv[0]:
 *
 *   edr_log  [work_us] [stall_every] [stall_us]   event data recorder, prio 10: writes a record
 *                                                 (busy work_us), and every stall_every-th record
 *                                                 its storage stalls for stall_us (0 = never)
 *   diag_svc                                       diagnostics hop, prio 20: forwards to edr_log synchronously
 *   brake_ctl MODE [threads]                       brake controller, prio 40: answers brake_pedal
 *        MODE pulse  : reply, record via MsgSendPulse (never blocks)            good
 *             before : MsgSend the record to edr_log, then reply                bad (hidden wait)
 *             after  : reply, then MsgSend the record (blocks the next pedal in the queue)
 *             chain  : MsgSend to diag_svc (which waits on edr_log), then reply bad (2 hops)
 *   brake_pedal [count] [period_us]                pedal sensor, prio 50: one request per period
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <errno.h>
#include <libgen.h>
#include <pthread.h>
#include <sched.h>
#include <sys/neutrino.h>
#include <sys/dispatch.h>
#include <sys/iomsg.h>
#include <sys/syspage.h>

#define REQ_BRAKE  0x01
#define REQ_RECORD 0x02
#define PULSE_RECORD (_PULSE_CODE_MINAVAIL + 1)

typedef struct { uint16_t type, subtype; uint32_t seq, pedal; } bf_req_t;
typedef struct { uint32_t seq, pressure; } bf_rep_t;
typedef union { uint16_t type; struct _pulse pulse; bf_req_t req; } bf_msg_t;

enum { M_PULSE, M_BEFORE, M_AFTER, M_CHAIN };
static int g_mode, g_work_us = 30, g_stall_every = 0, g_stall_us = 20000;
static name_attach_t *g_att;
static uint64_t g_cps;

static void set_prio(int prio) {
    struct sched_param sp = { .sched_priority = prio };
    pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp);
}

static void busy_us(int us) {                       /* real CPU work, not a timer sleep */
    uint64_t end = ClockCycles() + (uint64_t)us * g_cps / 1000000u;
    while (ClockCycles() < end) { }
}

static int housekeeping(int rcvid, bf_msg_t *m) {
    if (rcvid == 0) {
        if (m->pulse.code == _PULSE_CODE_DISCONNECT) ConnectDetach(m->pulse.scoid);
        return 1;
    }
    if (m->type == _IO_CONNECT) { MsgReply(rcvid, EOK, NULL, 0); return 1; }
    if (m->type > _IO_BASE && m->type <= _IO_MAX) { MsgError(rcvid, ENOSYS); return 1; }
    return 0;
}

static int open_retry(const char *name) {
    int c = -1;
    for (int i = 0; i < 50 && c == -1; i++) { c = name_open(name, 0); if (c == -1) usleep(100000); }
    if (c == -1) { fprintf(stderr, "name_open %s: %s\n", name, strerror(errno)); exit(1); }
    return c;
}

static void write_record(void) {
    static unsigned n;
    busy_us(g_work_us);
    if (g_stall_every && ++n % (unsigned)g_stall_every == 0) usleep(g_stall_us);   /* storage stall */
}

static int run_edr(void) {
    set_prio(10);
    if (!(g_att = name_attach(NULL, "edr_log", 0))) { perror("name_attach"); return 1; }
    pthread_setname_np(pthread_self(), "edr_writer");
    for (;;) {
        bf_msg_t m;
        int rcvid = MsgReceive(g_att->chid, &m, sizeof m, NULL);
        if (rcvid == -1) { perror("MsgReceive"); return 1; }
        if (rcvid == 0 && m.pulse.code == PULSE_RECORD) { write_record(); continue; }
        if (housekeeping(rcvid, &m)) continue;
        write_record();
        bf_rep_t ack = { m.req.seq, 0 };
        MsgReply(rcvid, EOK, &ack, sizeof ack);
    }
}

static int run_diag(void) {
    set_prio(20);
    if (!(g_att = name_attach(NULL, "diag_svc", 0))) { perror("name_attach"); return 1; }
    int edr = open_retry("edr_log");
    pthread_setname_np(pthread_self(), "diag_worker");
    for (;;) {
        bf_msg_t m;
        int rcvid = MsgReceive(g_att->chid, &m, sizeof m, NULL);
        if (rcvid == -1) { perror("MsgReceive"); return 1; }
        if (housekeeping(rcvid, &m)) continue;
        bf_req_t rec = { REQ_RECORD, 0, m.req.seq, m.req.pedal };
        bf_rep_t ack;
        MsgSend(edr, &rec, sizeof rec, &ack, sizeof ack);
        MsgReply(rcvid, EOK, &ack, sizeof ack);
    }
}

static void *ctl_thread(void *arg) {
    char name[16];
    snprintf(name, sizeof name, "ctl-%d", (int)(intptr_t)arg);
    pthread_setname_np(pthread_self(), name);
    set_prio(40);
    int rec_coid = open_retry(g_mode == M_CHAIN ? "diag_svc" : "edr_log");
    for (;;) {
        bf_msg_t m;
        int rcvid = MsgReceive(g_att->chid, &m, sizeof m, NULL);
        if (rcvid == -1) { perror("MsgReceive"); return NULL; }
        if (housekeeping(rcvid, &m)) continue;
        if (m.req.type != REQ_BRAKE) { MsgError(rcvid, EINVAL); continue; }
        busy_us(20);                                                   /* compute brake pressure */
        bf_rep_t rep = { m.req.seq, m.req.pedal * 3u / 2u };
        bf_req_t rec = { REQ_RECORD, 0, m.req.seq, rep.pressure };
        bf_rep_t ack;
        switch (g_mode) {
        case M_PULSE:
            MsgReply(rcvid, EOK, &rep, sizeof rep);
            MsgSendPulse(rec_coid, -1, PULSE_RECORD, (int)m.req.seq);
            break;
        case M_AFTER:
            MsgReply(rcvid, EOK, &rep, sizeof rep);
            MsgSend(rec_coid, &rec, sizeof rec, &ack, sizeof ack);
            break;
        case M_BEFORE:
        case M_CHAIN:
            MsgSend(rec_coid, &rec, sizeof rec, &ack, sizeof ack);       /* "make the record reliable" */
            MsgReply(rcvid, EOK, &rep, sizeof rep);
            break;
        }
    }
}

static int run_ctl(int argc, char **argv) {
    const char *mode = argc > 1 ? argv[1] : "pulse";
    int threads = argc > 2 ? atoi(argv[2]) : 1;
    g_mode = !strcmp(mode, "before") ? M_BEFORE : !strcmp(mode, "after") ? M_AFTER
           : !strcmp(mode, "chain") ? M_CHAIN : M_PULSE;
    if (!(g_att = name_attach(NULL, "brake_ctl", 0))) { perror("name_attach"); return 1; }
    for (int i = 1; i < threads; i++) { pthread_t t; pthread_create(&t, NULL, ctl_thread, (void *)(intptr_t)i); }
    ctl_thread((void *)0);
    return 0;
}

static int cmp_u64(const void *a, const void *b) {
    uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b;
    return x < y ? -1 : x > y;
}

static int run_pedal(int argc, char **argv) {
    int count = argc > 1 ? atoi(argv[1]) : 200, period = argc > 2 ? atoi(argv[2]) : 1000;
    set_prio(50);
    int ctl = open_retry("brake_ctl");
    pthread_setname_np(pthread_self(), "pedal");
    uint64_t *lat = calloc((size_t)count, sizeof *lat);
    for (int i = 0; i < count; i++) {
        bf_req_t r = { REQ_BRAKE, 0, (uint32_t)i + 1, (uint32_t)(i % 100) };
        bf_rep_t rep;
        uint64_t t0 = ClockCycles();
        if (MsgSend(ctl, &r, sizeof r, &rep, sizeof rep) == -1) { perror("MsgSend"); return 1; }
        lat[i] = ClockCycles() - t0;
        if (period) usleep(period);
    }
    qsort(lat, (size_t)count, sizeof *lat, cmp_u64);
    double k = 1e6 / (double)g_cps;
    printf("requests=%d p50_us=%.1f p99_us=%.1f max_us=%.1f\n", count,
           lat[count / 2] * k, lat[(count * 99) / 100 - (count >= 100 ? 0 : 0)] * k, lat[count - 1] * k);
    return 0;
}

int main(int argc, char **argv) {
    g_cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    const char *role = basename(argv[0]);
    if (!strcmp(role, "edr_log")) {
        if (argc > 1) g_work_us = atoi(argv[1]);
        if (argc > 2) g_stall_every = atoi(argv[2]);
        if (argc > 3) g_stall_us = atoi(argv[3]);
        return run_edr();
    }
    if (!strcmp(role, "diag_svc"))    return run_diag();
    if (!strcmp(role, "brake_ctl"))   return run_ctl(argc, argv);
    if (!strcmp(role, "brake_pedal")) return run_pedal(argc, argv);
    fprintf(stderr, "run as edr_log, diag_svc, brake_ctl or brake_pedal\n");
    return 2;
}
