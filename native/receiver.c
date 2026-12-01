// GPL-3.0. Adapted from the UxPlay callback API. stdout is a private framed pipe.
#include <arpa/inet.h>
#include <errno.h>
#include <dns_sd.h>
#include <ifaddrs.h>
#include <net/if.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include "raop.h"

static _Atomic uint32_t owner;
static FILE *media;
static pthread_mutex_t output = PTHREAD_MUTEX_INITIALIZER;
char manina_dns_host[64];
uint32_t manina_dns_interface;

// The sender is admitted by its LAN IPv4. Give it an A-only Bonjour target on
// the same interface, even when the Mac also advertises IPv6 or VPN addresses.
static void record_registered(DNSServiceRef ref, DNSRecordRef record, DNSServiceFlags flags,
                              DNSServiceErrorType error, void *ctx) {
    if (error) _exit(1);
}

static DNSServiceRef publish_address(const char *ip, const unsigned char mac[6]) {
    struct in_addr addr;
    struct ifaddrs *interfaces;
    if (inet_pton(AF_INET, ip, &addr) != 1 || getifaddrs(&interfaces)) return NULL;
    for (struct ifaddrs *i = interfaces; i; i = i->ifa_next) {
        if (i->ifa_addr && i->ifa_addr->sa_family == AF_INET &&
            ((struct sockaddr_in *)i->ifa_addr)->sin_addr.s_addr == addr.s_addr) {
            manina_dns_interface = if_nametoindex(i->ifa_name);
            break;
        }
    }
    freeifaddrs(interfaces);
    if (!manina_dns_interface) return NULL;
    snprintf(manina_dns_host, sizeof(manina_dns_host), "manina-%02x%02x%02x%02x%02x%02x.local.",
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    DNSServiceRef service = NULL;
    DNSRecordRef record;
    if (DNSServiceCreateConnection(&service)) return NULL;
    if (DNSServiceRegisterRecord(service, &record, kDNSServiceFlagsUnique, manina_dns_interface,
        manina_dns_host, kDNSServiceType_A, kDNSServiceClass_IN, sizeof(addr), &addr, 120,
        record_registered, NULL)) {
        DNSServiceRefDeallocate(service);
        return NULL;
    }
    return service;
}

int manina_peer_allowed(const struct sockaddr_storage *addr) {
    if (addr->ss_family != AF_INET) return 0;
    uint32_t src = ((const struct sockaddr_in *)addr)->sin_addr.s_addr;
    return src == atomic_load(&owner);
}

// Type, payload length, RTP timestamp, then payload. One writer at a time.
static void event(char type, const void *data, uint32_t n, uint32_t ts) {
    pthread_mutex_lock(&output);
    int ok = fputc(type, media) != EOF && fwrite(&n, 4, 1, media) == 1 &&
             fwrite(&ts, 4, 1, media) == 1 && (!n || fwrite(data, 1, n, media) == n) &&
             fflush(media) == 0;
    pthread_mutex_unlock(&output);
    if (!ok) _exit(0);
}
static void video(void *ctx, raop_ntp_t *ntp, video_decode_struct *d) {
    if (!d->is_h265 && d->data_len > 0) event('V', d->data, d->data_len, 0);
}
static void audio(void *ctx, raop_ntp_t *ntp, audio_decode_struct *d) {
    if (d->ct == 8 && d->data_len > 0) event('A', d->data, d->data_len, d->rtp_time);
}
static void running(void *ctx, bool on) { event(on ? 'B' : 'E', NULL, 0, 0); }
static void connected(void *ctx) { event('C', NULL, 0, 0); }
static int codec(void *ctx, video_codec_t c, unsigned short sw, unsigned short sh,
                 unsigned short x, unsigned short y, unsigned short w, unsigned short h) {
    return c == VIDEO_CODEC_H264 ? 0 : -1;
}
static void format(void *ctx, unsigned char *ct, unsigned short *spf, bool *screen, bool *is_media, uint64_t *fmt) {}
static void noop(void *ctx) {}
static void reset(void *ctx, reset_type_t why) {}
static double volume(void *ctx) { return 0; }
static void register_client(void *ctx, const char *id, const char *pk, const char *name) {}
static bool registered(void *ctx, const char *key) { return false; }
static const char *password(void *ctx, int *len) { *len = 0; return NULL; }
static void client(void *ctx, char *id, char *model, char *name, bool *admit) {
    if (model) event('M', model, strnlen(model, 50), 0);
}
static void quiet(void *ctx, int level, const char *msg) {}

int main(int argc, char **argv) {
    if (argc != 7 && argc != 8) return 2;  // name, MAC, key, width, height, fps, optional LAN IPv4
    unsigned char mac[6];
    if (sscanf(argv[2], "%hhx:%hhx:%hhx:%hhx:%hhx:%hhx", &mac[0], &mac[1], &mac[2],
               &mac[3], &mac[4], &mac[5]) != 6) return 2;
    media = fdopen(dup(STDOUT_FILENO), "wb");
    if (!media || !freopen("/dev/null", "w", stdout)) return 1;
    signal(SIGPIPE, SIG_IGN);
    DNSServiceRef address = argc == 8 ? publish_address(argv[7], mac) : NULL;
    if (argc == 8 && !address) return 1;
    atomic_store(&owner, htonl(INADDR_LOOPBACK));
    raop_callbacks_t cb = {.audio_process=audio, .video_process=video,
        .video_set_codec_and_size=codec, .mirror_video_running=running, .video_reset=reset, .conn_init=connected,
        .audio_get_format=format, .audio_set_client_volume=volume, .conn_feedback=noop, .report_client_request=client,
        .register_client=register_client, .passwd=password, .check_register=registered, .video_pause=noop, .video_resume=noop};
    ntp_global_init();
    int err = 0;
    dnssd_t *dns = dnssd_init(argv[1], strlen(argv[1]), (char *)mac, 6, 0, &err);
    if (!dns || err) return 1;
    raop_t *r = raop_init(&cb);
    if (!r) return 1;
    raop_set_log_callback(r, quiet, NULL);
    if (raop_init2(r, 0, argv[2], argv[3])) return 1;
    raop_set_dnssd(r, dns);
    for (int bit=0; bit<64; bit++) dnssd_set_airplay_features(dns, bit, (0x5A7FFEE6ULL >> bit) & 1);
    raop_set_plist(r, "width", atoi(argv[4]));
    raop_set_plist(r, "height", atoi(argv[5]));
    raop_set_plist(r, "maxFPS", atoi(argv[6]));
    unsigned short port = 0;
    if (raop_start_httpd(r, &port) < 0 || !port) return 1;
    raop_set_port(r, port);
    if (dnssd_register_raop(dns, port) || dnssd_register_airplay(dns, port)) return 1;
    event('R', NULL, 0, port);

    // Commands are short complete lines sent atomically by our single pipe writer.
    setvbuf(stdin, NULL, _IONBF, 0);
    struct pollfd fds[4] = {{STDIN_FILENO, POLLIN, 0},
        {dnssd_get_service_fd(dns, 0), POLLIN, 0}, {dnssd_get_service_fd(dns, 1), POLLIN, 0},
        {address ? DNSServiceRefSockFD(address) : -1, POLLIN, 0}};
    for (;;) {
        if (poll(fds, 4, -1) < 0) { if (errno == EINTR) continue; break; }
        if (fds[0].revents) {
            char line[100], ip[INET_ADDRSTRLEN];
            int w, h, fps;
            if (!fgets(line, sizeof line, stdin)) break;
            if (sscanf(line, "owner %15s", ip) == 1) {
                struct in_addr a;
                if (inet_pton(AF_INET, ip, &a) && atomic_exchange(&owner, a.s_addr) != a.s_addr)
                    raop_remove_known_connections(r);
            } else if (sscanf(line, "display %d %d %d", &w, &h, &fps) == 3) {
                raop_set_plist(r, "width", w);
                raop_set_plist(r, "height", h);
                raop_set_plist(r, "maxFPS", fps);
            }
        }
        for (int i=1; i<3; i++) if (fds[i].revents && dnssd_process_service(dns, i-1)) return 1;
        if (fds[3].revents && DNSServiceProcessResult(address)) return 1;
    }
    raop_destroy(r);
    dnssd_destroy(dns);
    if (address) DNSServiceRefDeallocate(address);
    return 0;
}
