/*
 * Demo fixture for reply-path checking on QNX 8.0: native message passing only.
 * One source, roles picked by argv[0]:
 *
 *   lh_audit   [audit_us]                 records a decision (sleeps audit_us); replies
 *   lh_policy  [audit_us]                 asks audit synchronously, then replies (a 2-hop chain)
 *   lh_control MODE [threads]             takes client requests, decides, and records to audit
 *        MODE  after  : reply to the client, then MsgSend to audit           (baseline)
 *              before : MsgSend to audit, then reply                          (regression)
 *              pulse  : MsgSendPulse to audit (no wait), then reply           (async, allowed)
 *              chain  : MsgSend to policy (which waits on audit), then reply  (hidden 2-hop wait)
 *        threads: number of receiving threads (default 1)
 *   lh_client  [count] [gap_us]           sends count requests, gap_us apart
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <errno.h>
#include <libgen.h>
#include <pthread.h>
#include <sys/neutrino.h>
#include <sys/dispatch.h>
#include <sys/iomsg.h>
#include <sys/syspage.h>

#define REQ_DECIDE 0x01
#define REQ_AUDIT  0x02
#define PULSE_AUDIT (_PULSE_CODE_MINAVAIL + 1)

typedef struct { uint16_t type, subtype; uint32_t seq, value; } lh_req_t;
typedef struct { uint32_t seq, decision; } lh_rep_t;
typedef union { uint16_t type; struct _pulse pulse; lh_req_t req; } lh_msg_t;

enum { M_AFTER, M_BEFORE, M_PULSE, M_CHAIN };
static int g_mode, g_audit_us = 2000;
static name_attach_t *g_att;

static int housekeeping(int rcvid, lh_msg_t *m) {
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

/* audit: a "recorder" that takes audit_us to persist each record */
static int run_audit(void) {
    if (!(g_att = name_attach(NULL, "lh_audit", 0))) { perror("name_attach"); return 1; }
    pthread_setname_np(pthread_self(), "audit");
    for (;;) {
        lh_msg_t m;
        int rcvid = MsgReceive(g_att->chid, &m, sizeof m, NULL);
        if (rcvid == -1) { perror("MsgReceive"); return 1; }
        if (rcvid == 0 && m.pulse.code == PULSE_AUDIT) { if (g_audit_us) usleep(g_audit_us); continue; }
        if (housekeeping(rcvid, &m)) continue;
        if (g_audit_us) usleep(g_audit_us);
        lh_rep_t ack = { m.req.seq, 0 };
        MsgReply(rcvid, EOK, &ack, sizeof ack);
    }
}

/* policy: middle hop that consults audit before answering */
static int run_policy(void) {
    if (!(g_att = name_attach(NULL, "lh_policy", 0))) { perror("name_attach"); return 1; }
    int audit = open_retry("lh_audit");
    pthread_setname_np(pthread_self(), "policy");
    for (;;) {
        lh_msg_t m;
        int rcvid = MsgReceive(g_att->chid, &m, sizeof m, NULL);
        if (rcvid == -1) { perror("MsgReceive"); return 1; }
        if (housekeeping(rcvid, &m)) continue;
        lh_req_t a = { REQ_AUDIT, 0, m.req.seq, m.req.value };
        lh_rep_t ack;
        MsgSend(audit, &a, sizeof a, &ack, sizeof ack);
        MsgReply(rcvid, EOK, &ack, sizeof ack);
    }
}

static void *control_thread(void *arg) {
    char name[16];
    snprintf(name, sizeof name, "control-%d", (int)(intptr_t)arg);
    pthread_setname_np(pthread_self(), name);
    int audit = open_retry(g_mode == M_CHAIN ? "lh_policy" : "lh_audit");
    for (;;) {
        lh_msg_t m;
        int rcvid = MsgReceive(g_att->chid, &m, sizeof m, NULL);
        if (rcvid == -1) { perror("MsgReceive"); return NULL; }
        if (housekeeping(rcvid, &m)) continue;
        if (m.req.type != REQ_DECIDE) { MsgError(rcvid, EINVAL); continue; }
        lh_rep_t rep = { m.req.seq, (m.req.value * 7u + 3u) % 100u };      /* the control decision */
        lh_req_t a = { REQ_AUDIT, 0, m.req.seq, rep.decision };
        lh_rep_t ack;
        switch (g_mode) {
        case M_AFTER:
            MsgReply(rcvid, EOK, &rep, sizeof rep);
            MsgSend(audit, &a, sizeof a, &ack, sizeof ack);
            break;
        case M_BEFORE:
        case M_CHAIN:
            MsgSend(audit, &a, sizeof a, &ack, sizeof ack);
            MsgReply(rcvid, EOK, &rep, sizeof rep);
            break;
        case M_PULSE:
            MsgSendPulse(audit, -1, PULSE_AUDIT, (int)m.req.seq);
            MsgReply(rcvid, EOK, &rep, sizeof rep);
            break;
        }
    }
}

static int run_control(int argc, char **argv) {
    const char *mode = argc > 1 ? argv[1] : "after";
    int threads = argc > 2 ? atoi(argv[2]) : 1;
    g_mode = !strcmp(mode, "before") ? M_BEFORE : !strcmp(mode, "pulse") ? M_PULSE
           : !strcmp(mode, "chain") ? M_CHAIN : M_AFTER;
    if (!(g_att = name_attach(NULL, "lh_control", 0))) { perror("name_attach"); return 1; }
    for (int i = 1; i < threads; i++) {
        pthread_t t;
        pthread_create(&t, NULL, control_thread, (void *)(intptr_t)i);
    }
    control_thread((void *)0);
    return 0;
}

static int run_client(int argc, char **argv) {
    int count = argc > 1 ? atoi(argv[1]) : 100, gap = argc > 2 ? atoi(argv[2]) : 1000;
    int ctl = open_retry("lh_control");
    pthread_setname_np(pthread_self(), "client");
    uint64_t cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec, total = 0, worst = 0;
    for (int i = 1; i <= count; i++) {
        lh_req_t r = { REQ_DECIDE, 0, (uint32_t)i, (uint32_t)i };
        lh_rep_t rep;
        uint64_t t0 = ClockCycles();
        if (MsgSend(ctl, &r, sizeof r, &rep, sizeof rep) == -1) { perror("MsgSend"); return 1; }
        uint64_t dt = ClockCycles() - t0;
        total += dt; if (dt > worst) worst = dt;
        if (gap) usleep(gap);
    }
    printf("requests=%d mean_us=%.1f worst_us=%.1f\n", count,
           (double)total / count * 1e6 / cps, (double)worst * 1e6 / cps);
    return 0;
}

int main(int argc, char **argv) {
    const char *role = basename(argv[0]);
    if (!strcmp(role, "lh_audit"))   { if (argc > 1) g_audit_us = atoi(argv[1]); return run_audit(); }
    if (!strcmp(role, "lh_policy"))  return run_policy();
    if (!strcmp(role, "lh_control")) return run_control(argc, argv);
    if (!strcmp(role, "lh_client"))  return run_client(argc, argv);
    fprintf(stderr, "run as lh_audit, lh_policy, lh_control or lh_client\n");
    return 2;
}
