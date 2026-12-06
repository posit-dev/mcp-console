#include <fcntl.h>
#include <spawn.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static int observations;

__attribute__((constructor)) static void observe_only_console(void) {
    observations = open(getenv("CACHE_TEST_GETCONF_OBSERVATIONS"),
                        O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0600);
    if (observations < 0) _exit(125);
    unsetenv("CACHE_TEST_GETCONF_OBSERVATIONS");
    unsetenv("DYLD_INSERT_LIBRARIES");
}

static int observe_spawn(pid_t *pid, const char *path,
                         const posix_spawn_file_actions_t *actions,
                         const posix_spawnattr_t *attributes,
                         char *const arguments[], char *const environment[]) {
    int result = posix_spawnp(pid, path, actions, attributes, arguments, environment);
    if (result == 0 && strcmp(path, "/usr/bin/getconf") == 0 &&
        arguments[1] && strcmp(arguments[1], "DARWIN_USER_TEMP_DIR") == 0 &&
        arguments[2] == NULL) {
        const char marker[] = "CACHE_TEST_CEILING=";
        char present = '0';
        for (char *const *entry = environment; *entry; ++entry) {
            if (strncmp(*entry, marker, sizeof(marker) - 1) == 0) {
                present = '1';
                break;
            }
        }
        if (write(observations, &present, 1) != 1) _exit(125);
    }
    return result;
}

__attribute__((used)) static struct { const void *replacement; const void *original; }
interpose_spawn __attribute__((section("__DATA,__interpose"))) = {
    (const void *)&observe_spawn, (const void *)&posix_spawnp
};
