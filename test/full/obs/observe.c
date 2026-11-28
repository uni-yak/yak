#include <stdint.h>
#ifdef _WIN32
#include <windows.h>
#endif

extern uint64_t exercise(uint8_t mode) __asm__("yak$tuple_observe$f1");
extern uint64_t yak_rt_try_write(const unsigned char *, uint64_t);
extern uint64_t __real_yak_rt_clone_value(const unsigned char *, unsigned char *, const uint32_t *);

struct allocation { unsigned char *address; uint64_t size; unsigned byte; unsigned live; };
static struct allocation owned[8];
static int events[16];
static unsigned used, event_count, clone_calls, attempts, cloning, fail_after, bad;
static const unsigned bytes[] = {11, 22, 33, 44, 55, 66, 77};

/* 分配用正序号，释放用负序号，零是注入的失败。 */
static void event(int id) {
    if (event_count < sizeof events / sizeof events[0]) events[event_count++] = id;
    else ++bad;
}

static int inject(void) {
    if (cloning && ++attempts == fail_after) { event(0); return 1; }
    return 0;
}

static void remember(unsigned char *p, uint64_t size) {
    if (!p || used >= sizeof owned / sizeof owned[0]) { ++bad; return; }
    for (unsigned i = 0; i < used; ++i) if (owned[i].live && owned[i].address == p) ++bad;
    unsigned byte_index = cloning ? attempts - 1 : used;
    if (byte_index >= sizeof bytes / sizeof bytes[0] || size != (cloning ? 1u : 4u)) { ++bad; return; }
    owned[used] = (struct allocation){p, size, bytes[byte_index], 1};
    event((int)++used);
}

static int forget(unsigned char *p, uint64_t size) {
    for (unsigned i = used; i != 0; --i) {
        struct allocation *entry = &owned[i - 1];
        if (entry->address == p && entry->live) {
            if ((size && size != entry->size) || *p != entry->byte) ++bad;
            entry->live = 0;
            event(-(int)i);
            return 1;
        }
    }
    /* 不把未知或重复的地址交给真实释放服务。 */
    ++bad;
    return 0;
}

#ifdef _WIN32
extern LPVOID (WINAPI *__real___imp_HeapAlloc)(HANDLE, DWORD, SIZE_T);
extern BOOL (WINAPI *__real___imp_HeapFree)(HANDLE, DWORD, LPVOID);
static LPVOID WINAPI observe_alloc(HANDLE heap, DWORD flags, SIZE_T size) {
    if (inject()) return 0;
    unsigned char *p = __real___imp_HeapAlloc(heap, flags, size);
    remember(p, size);
    return p;
}
static BOOL WINAPI observe_free(HANDLE heap, DWORD flags, LPVOID p) {
    if (!forget(p, 0)) return FALSE;
    BOOL ok = __real___imp_HeapFree(heap, flags, p);
    if (!ok) ++bad;
    return ok;
}
LPVOID (WINAPI *__wrap___imp_HeapAlloc)(HANDLE, DWORD, SIZE_T) = observe_alloc;
BOOL (WINAPI *__wrap___imp_HeapFree)(HANDLE, DWORD, LPVOID) = observe_free;
#else
extern void *__real_yak_rt_alloc(uint64_t);
extern void __real_yak_rt_free(uint64_t, uint64_t);
void *__wrap_yak_rt_alloc(uint64_t size) {
    if (inject()) return 0;
    unsigned char *p = __real_yak_rt_alloc(size);
    remember(p, size);
    return p;
}
void __wrap_yak_rt_free(uint64_t p, uint64_t size) {
    if (!size) ++bad;
    if (forget((unsigned char *)(uintptr_t)p, size)) __real_yak_rt_free(p, size);
}
#endif

uint64_t __wrap_yak_rt_clone_value(const unsigned char *src, unsigned char *dst, const uint32_t *shape) {
    ++clone_calls;
    cloning = 1;
    uint64_t result = __real_yak_rt_clone_value(src, dst, shape);
    cloning = 0;
    /* 在 Yak 的错误边清理源之前，核验运行时已逆序回滚克隆前缀而不触碰源。 */
    if (fail_after) {
        if (result != 1 || used != 5 || event_count != 8 || events[5] != 0 || events[6] != -5 || events[7] != -4 ||
            owned[3].live || owned[4].live) ++bad;
    } else if (result != 0 || used != 6 || event_count != 6 || !owned[3].live || !owned[4].live || !owned[5].live) ++bad;
    for (unsigned i = 0; i < 3; ++i) if (!owned[i].live || *owned[i].address != bytes[i]) ++bad;
    return result;
}

static int run(unsigned mode, unsigned fail, const int *expect, unsigned count) {
    used = event_count = clone_calls = attempts = cloning = bad = 0;
    fail_after = fail;
    uint64_t result = exercise((uint8_t)mode);
    if ((uint8_t)result != (fail ? 1u : 0u) || (fail ? (uint8_t)(result >> 32) != 0 : (result >> 32) != 42u)) ++bad;
    if (clone_calls != (mode == 3) || attempts != (mode == 3 ? 3u : 0u) || event_count != count) ++bad;
    for (unsigned i = 0; i < used; ++i) if (owned[i].live) ++bad;
    for (unsigned i = 0; i < count && i < event_count; ++i) if (events[i] != expect[i]) ++bad;
    /* 固定、可审计的单行轨迹：模式、载体标签、分配/释放顺序。 */
    unsigned char out[96];
    unsigned n = 0;
    out[n++] = '0' + (unsigned char)mode;
    out[n++] = '/'; out[n++] = '0' + (unsigned char)(uint8_t)result;
    out[n++] = ':';
    for (unsigned i = 0; i < event_count; ++i) {
        int id = events[i];
        out[n++] = ' ';
        if (id < 0) { out[n++] = '-'; id = -id; }
        out[n++] = '0' + (unsigned char)id;
    }
    out[n++] = '\n';
    if (yak_rt_try_write(out, n) != 0) ++bad;
    return bad != 0;
}

int observe(void) {
    static const int normal[] = {1, 2, 3, -3, -2, -1, 4, -4};
    static const int overwrite[] = {1, 2, 3, 4, 5, 6, -3, -2, -1, 7, -7, -6, -5, -4};
    static const int clone[] = {1, 2, 3, 4, 5, 6, -6, -5, -4, -3, -2, -1};
    static const int rollback[] = {1, 2, 3, 4, 5, 0, -5, -4, -3, -2, -1};
    static const int jumps[] = {1, 2, 3, -3, -2, 4, 5, -5, -4, -1};
    int status = run(0, 0, normal, sizeof normal / sizeof normal[0]);
    status |= run(1, 0, normal, sizeof normal / sizeof normal[0]);
    status |= run(2, 0, overwrite, sizeof overwrite / sizeof overwrite[0]);
    status |= run(3, 0, clone, sizeof clone / sizeof clone[0]);
    status |= run(3, 3, rollback, sizeof rollback / sizeof rollback[0]);
    status |= run(4, 0, jumps, sizeof jumps / sizeof jumps[0]);
    return status;
}

#ifdef _WIN32
int main(void) { return observe(); }
#else
__asm__(".text\n.globl observe_start\nobserve_start:\n"
        "andq $-16,%rsp\ncall observe\nmovl %eax,%edi\njmp yak_rt_exit\n");
#endif
