cmake_minimum_required(VERSION 3.21) # 3.21: the C17 dialect below
project(ape_get C)

# One static library per module, one `ape-get` executable, sizes gated per
# release. A module with no sources yet builds as an empty archive.

if(NOT CMAKE_TOOLCHAIN_FILE)
  message(FATAL_ERROR "configure with -DCMAKE_TOOLCHAIN_FILE=toolchain/cosmo.cmake")
endif()

set(CMAKE_C_STANDARD 17)
set(CMAKE_C_STANDARD_REQUIRED ON)

# Self-integration: ON for direct releases; packagers (rpm/nix/brew) build
# -DAPEGET_SELF=OFF and the mechanism is absent from the binary.
option(APEGET_SELF "Compile self-integration in " ON)
set(APEGET_VERSION "2.0.0" CACHE STRING
    "Version baked into the self manifest ")
if(APEGET_SELF)
  add_compile_definitions(APEGET_SELF=1)
endif()
add_compile_definitions(APEGET_VERSION="${APEGET_VERSION}")

file(READ ${CMAKE_SOURCE_DIR}/src/main/deps.mk DEPS_MK)

# Vendored mbed TLS 3.6.x (PIN file), trimmed by toolchain/mbedtls_apeget.h
# to a TLS 1.2 client. Only `crypto` may link this.
file(GLOB MBED_SRCS ${CMAKE_SOURCE_DIR}/vendor/mbedtls/library/*.c)
# error.c is the full mbedtls_strerror string table (~14 KB/arch retained);
# crypto.c carries a compact mapper for the reachable codes instead.
list(FILTER MBED_SRCS EXCLUDE REGEX "/error\\.c$")
add_library(mbedall STATIC ${MBED_SRCS})
target_include_directories(mbedall PUBLIC ${CMAKE_SOURCE_DIR}/vendor/mbedtls/include)
target_include_directories(mbedall PRIVATE ${CMAKE_SOURCE_DIR}/vendor/mbedtls/library)
target_compile_definitions(mbedall PUBLIC
  MBEDTLS_CONFIG_FILE="${CMAKE_SOURCE_DIR}/toolchain/mbedtls_apeget.h")
target_compile_options(mbedall PRIVATE -w)

# Vendored liblzma 5.8.4 decoder subset (PIN file): .xz container,
# LZMA1+LZMA2, small CRC32/CRC64/SHA-256 checks. No encoders at all.
file(GLOB LZMA_SRCS ${CMAKE_SOURCE_DIR}/vendor/liblzma/lib/*.c)
add_library(lzmadec STATIC ${LZMA_SRCS})
target_include_directories(lzmadec PUBLIC ${CMAKE_SOURCE_DIR}/vendor/liblzma/include)
target_include_directories(lzmadec PRIVATE ${CMAKE_SOURCE_DIR}/vendor/liblzma/lib
  ${CMAKE_SOURCE_DIR}/vendor/liblzma/tuklib)
target_compile_options(lzmadec PRIVATE -w
  -include ${CMAKE_SOURCE_DIR}/toolchain/lzma_apeget.h)

# Vendored xdelta3 3.2.2 decoder subset (PIN file): VCDIFF decode only;
# the encoder, secondary compressors, CLI and tests compile out or are
# not vendored (toolchain/xdelta3_apeget.h).
add_library(xdelta3dec STATIC ${CMAKE_SOURCE_DIR}/vendor/xdelta3/xdelta3.c)
target_include_directories(xdelta3dec PUBLIC ${CMAKE_SOURCE_DIR}/vendor/xdelta3)
# the -include is INTERFACE so consumers that include xdelta3.h get the
# same config macros the header probes (liblzma needs no such thing;
# xdelta3.h checks SIZEOF_* at include time)
target_compile_options(xdelta3dec PRIVATE -w
  -include ${CMAKE_SOURCE_DIR}/toolchain/xdelta3_apeget.h)
target_compile_options(xdelta3dec INTERFACE
  -include ${CMAKE_SOURCE_DIR}/toolchain/xdelta3_apeget.h)
string(REGEX REPLACE "\n" ";" DEPS_LINES "${DEPS_MK}")
set(APESRC_MODULES "")
foreach(line ${DEPS_LINES})
  string(REGEX REPLACE "#.*" "" line "${line}")
  string(REGEX MATCH "^ *([a-z_]+):" hit "${line}")
  if(hit)
    list(APPEND APESRC_MODULES "${CMAKE_MATCH_1}")
  endif()
endforeach()

set(APESRC_LIBS "")
foreach(mod ${APESRC_MODULES})
  if(mod STREQUAL "main")
    continue()
  endif()
  # Module = flat src/main/<mod>.c plus optional src/main/<mod>/*.c parts;
  # CONFIGURE_DEPENDS re-runs the glob as sources appear between configures.
  file(GLOB mod_sources CONFIGURE_DEPENDS
       ${CMAKE_SOURCE_DIR}/src/main/${mod}.c
       ${CMAKE_SOURCE_DIR}/src/main/${mod}/*.c)
  if(NOT mod_sources)
    # modules gain sources test-first; an empty module is a valid empty
    # archive so the DAG and link structure exist before behaviour does
    set(mod_sources ${CMAKE_BINARY_DIR}/gen/${mod}_stub.c)
    file(WRITE ${mod_sources} "/* placeholder: no sources yet */\n")
  endif()
  add_library(m_${mod} STATIC ${mod_sources})
  target_include_directories(m_${mod} PUBLIC ${CMAKE_SOURCE_DIR}/src/main)
  list(APPEND APESRC_LIBS m_${mod})
endforeach()

# dispatch lives in main.c; command bodies in main/*.c
file(GLOB MAIN_PARTS CONFIGURE_DEPENDS ${CMAKE_SOURCE_DIR}/src/main/main/*.c)
add_executable(ape-get ${CMAKE_SOURCE_DIR}/src/main/main.c ${MAIN_PARTS})

# the one module allowed to consume mbed TLS (crypto row)
target_link_libraries(m_crypto PUBLIC mbedall)
target_link_libraries(m_txn PUBLIC m_crypto)
target_link_libraries(m_state PUBLIC m_crypto)

# the one module allowed to consume liblzma and xdelta3 (the decode stage)
target_link_libraries(m_pipeline PUBLIC lzmadec xdelta3dec m_proc)

# Embedded trust store: the CA bundle compiles into http;
# $APEGET_CA_BUNDLE overrides it at runtime.
find_program(PYTHON3_EMBED python3 REQUIRED)
set(CA_GEN ${CMAKE_BINARY_DIR}/gen/bundled_ca.c)
execute_process(COMMAND ${PYTHON3_EMBED} ${CMAKE_SOURCE_DIR}/toolchain/embed_ca.py
  ${CMAKE_SOURCE_DIR}/vendor/ca-bundle/cacert.pem ${CA_GEN}
  COMMAND_ERROR_IS_FATAL ANY)
target_sources(m_http PRIVATE ${CA_GEN})
target_link_libraries(m_http PUBLIC m_crypto)

# --no-undefined everywhere: an undeclared-but-used symbol fails the link.
target_link_options(ape-get PRIVATE -Wl,--no-undefined)
# deps.mk order is topological for headers, but static archives may reference
# each other both ways; the link group resolves the closure in any order.
# Raw -Wl, strings (not the LINKER: prefix) because that prefix in
# target_link_libraries needs CMake 4.0, far above the declared minimum.
target_link_libraries(ape-get PRIVATE -Wl,--start-group ${APESRC_LIBS} -Wl,--end-group)

# Packaging: per-arch ELF -> apelink with bundled loaders; bin/package.sh
# drives the three artefacts, CI gates the sizes (1.5 MB fat / 1 MB single).

enable_testing()
find_program(PYTHON3 python3 REQUIRED)

# Apple Silicon needs a native loader. Compile it once for the launchers,
# independently of the HOME/TMPDIR and compiler access of individual tests.
if(CMAKE_HOST_APPLE AND APEGET_ARCH STREQUAL "aarch64")
  set(APEGET_ARM_LOADER "${CMAKE_CURRENT_BINARY_DIR}/run/ape-loader")
  set(APEGET_ARM_LOADER_SOURCE "${COSMO_DIR}/bin/ape-m1.c")
  add_custom_command(OUTPUT "${APEGET_ARM_LOADER}"
    COMMAND ${CMAKE_COMMAND} -E make_directory "${CMAKE_CURRENT_BINARY_DIR}/run"
    COMMAND /usr/bin/cc -arch arm64 -w -O -o "${APEGET_ARM_LOADER}" "${APEGET_ARM_LOADER_SOURCE}"
    DEPENDS "${APEGET_ARM_LOADER_SOURCE}"
    VERBATIM)
  add_custom_target(ape_loader DEPENDS "${APEGET_ARM_LOADER}")
endif()

# A cross-compiled ELF is not directly executable by macOS. Package native
# test targets just like the product, and use an explicit shell entry point.
function(apeget_test_entry target result)
  if(CMAKE_HOST_APPLE)
    set(loader_source)
    set(loader /bin/sh)
    if(DEFINED APEGET_ARM_LOADER)
      set(loader_source -M "${APEGET_ARM_LOADER_SOURCE}")
      set(loader "${APEGET_ARM_LOADER}")
      add_dependencies(${target} ape_loader)
    endif()
    add_custom_command(TARGET ${target} POST_BUILD
      COMMAND /bin/sh "${COSMO_DIR}/bin/apelink" -s -V -1
        -l "${COSMO_DIR}/bin/ape-${APEGET_ARCH}.elf"
        ${loader_source}
        -o "$<TARGET_FILE:${target}>.com" "$<TARGET_FILE:${target}>"
      VERBATIM)
    set(entry "${CMAKE_CURRENT_BINARY_DIR}/run/${target}")
    file(GENERATE OUTPUT "${entry}"
      CONTENT "#!/bin/sh\nexec \"${loader}\" \"$<TARGET_FILE:${target}>.com\" \"$@\"\n"
      FILE_PERMISSIONS OWNER_READ OWNER_WRITE OWNER_EXECUTE GROUP_READ GROUP_EXECUTE WORLD_READ WORLD_EXECUTE)
    set(${result} "${entry}" PARENT_SCOPE)
  else()
    set(${result} "$<TARGET_FILE:${target}>" PARENT_SCOPE)
  endif()
endfunction()

apeget_test_entry(ape-get APEGET_TEST_EXE)
add_executable(test_commit_staging ${CMAKE_SOURCE_DIR}/src/test/ci/test_commit_staging.c)
target_link_libraries(test_commit_staging PRIVATE
  m_pipeline m_crypto m_fs m_path m_json mbedall)
apeget_test_entry(test_commit_staging COMMIT_STAGING_TEST_EXE)
add_test(NAME commit_staging_check
  COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/test_commit_staging.py
    --driver "${COMMIT_STAGING_TEST_EXE}")
add_executable(test_postcommit_cleanup ${CMAKE_SOURCE_DIR}/src/test/ci/test_postcommit_cleanup.c)
target_link_libraries(test_postcommit_cleanup PRIVATE m_path)
apeget_test_entry(test_postcommit_cleanup POSTCOMMIT_CLEANUP_TEST_EXE)
add_test(NAME postcommit_cleanup_check
  COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/test_postcommit_cleanup.py
    --driver "${POSTCOMMIT_CLEANUP_TEST_EXE}")
add_executable(test_preflight_names ${CMAKE_SOURCE_DIR}/src/test/ci/test_preflight_names.c)
target_link_libraries(test_preflight_names PRIVATE m_pipeline m_path m_json)
apeget_test_entry(test_preflight_names PREFLIGHT_NAMES_TEST_EXE)
add_test(NAME preflight_names_check COMMAND "${PREFLIGHT_NAMES_TEST_EXE}")
add_executable(test_journal_load ${CMAKE_SOURCE_DIR}/src/test/ci/test_journal_load.c)
target_link_libraries(test_journal_load PRIVATE
  -Wl,--start-group ${APESRC_LIBS} -Wl,--end-group)
apeget_test_entry(test_journal_load JOURNAL_LOAD_TEST_EXE)
add_test(NAME journal_load_check
  COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/test_journal_load.py
    --driver "${JOURNAL_LOAD_TEST_EXE}" --bin "${APEGET_TEST_EXE}")
add_executable(test_manifest_identity ${CMAKE_SOURCE_DIR}/src/test/ci/test_manifest_identity.c)
target_link_libraries(test_manifest_identity PRIVATE
  -Wl,--start-group ${APESRC_LIBS} -Wl,--end-group)
apeget_test_entry(test_manifest_identity MANIFEST_IDENTITY_TEST_EXE)
add_test(NAME manifest_identity_check
  COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/test_manifest_identity.py
    --driver "${MANIFEST_IDENTITY_TEST_EXE}" --bin "${APEGET_TEST_EXE}")
add_test(NAME recovery_identity_check
  COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/test_recovery_identity.py
    --bin "${APEGET_TEST_EXE}")
add_test(NAME uninstall_recovery_check
  COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/test_uninstall_recovery.py
    --bin "${APEGET_TEST_EXE}")
add_test(NAME query_purity_check
  COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/test_query_purity.py
    --bin "${APEGET_TEST_EXE}")
add_executable(test_tls_dates ${CMAKE_SOURCE_DIR}/src/test/ci/test_tls_dates.c)
target_link_libraries(test_tls_dates PRIVATE
  -Wl,--start-group ${APESRC_LIBS} -Wl,--end-group)
apeget_test_entry(test_tls_dates TLS_DATES_TEST_EXE)
add_test(NAME tls_dates_check
  COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/test_tls_dates.py
    --driver "${TLS_DATES_TEST_EXE}")
if(APEGET_SELF)
  add_executable(test_self_path ${CMAKE_SOURCE_DIR}/src/test/ci/test_self_path.c)
  target_link_libraries(test_self_path PRIVATE m_path)
  apeget_test_entry(test_self_path SELF_PATH_TEST_EXE)
  # the real-build check skips a path it cannot stat, so the fat and
  # single-arch builds are offered and used only when they exist
  add_test(NAME self_executable_path COMMAND "${SELF_PATH_TEST_EXE}"
    "${CMAKE_BINARY_DIR}/ape-get-x86_64.com"
    "${CMAKE_BINARY_DIR}/ape-get-aarch64.com"
    "${CMAKE_BINARY_DIR}/ape-get.com")
  add_executable(test_self_refresh ${CMAKE_SOURCE_DIR}/src/test/ci/test_self_refresh.c)
  target_link_libraries(test_self_refresh PRIVATE
    -Wl,--start-group ${APESRC_LIBS} -Wl,--end-group)
  apeget_test_entry(test_self_refresh SELF_REFRESH_TEST_EXE)
  add_test(NAME self_refresh_check
    COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/test_self_refresh.py
      --driver "${SELF_REFRESH_TEST_EXE}" --bin "${APEGET_TEST_EXE}")
  add_test(NAME self_pending_check
    COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/test_self_pending.py
      --driver "${SELF_REFRESH_TEST_EXE}" --bin "${APEGET_TEST_EXE}")
endif()

add_executable(test_tcp_connect ${CMAKE_SOURCE_DIR}/src/test/ci/test_tcp_connect.c)
target_link_libraries(test_tcp_connect PRIVATE m_crypto)
target_link_options(test_tcp_connect PRIVATE -Wl,--wrap=getaddrinfo)
apeget_test_entry(test_tcp_connect TCP_CONNECT_TEST_EXE)
add_test(NAME tcp_connect_check COMMAND "${TCP_CONNECT_TEST_EXE}")
set_tests_properties(tcp_connect_check PROPERTIES TIMEOUT 10)

# strict JSON acceptance (parser gates and the shared unescaper)
add_executable(test_json_strict ${CMAKE_SOURCE_DIR}/src/test/ci/test_json_strict.c)
target_link_libraries(test_json_strict PRIVATE m_json)
apeget_test_entry(test_json_strict JSON_STRICT_TEST_EXE)
add_test(NAME json_strict_check COMMAND "${JSON_STRICT_TEST_EXE}")

# allocator-fault proof: json.c compiled in, one realloc hook (N09)
add_executable(test_json_oom ${CMAKE_SOURCE_DIR}/src/test/ci/test_json_oom.c)
target_include_directories(test_json_oom PRIVATE ${CMAKE_SOURCE_DIR}/src/main)
apeget_test_entry(test_json_oom JSON_OOM_TEST_EXE)
add_test(NAME json_oom_check COMMAND "${JSON_OOM_TEST_EXE}")

# declared-size cap must refuse before touching the destination (N11)
add_executable(test_download_cap ${CMAKE_SOURCE_DIR}/src/test/ci/test_download_cap.c)
target_link_libraries(test_download_cap PRIVATE
  -Wl,--start-group ${APESRC_LIBS} -Wl,--end-group)
target_link_options(test_download_cap PRIVATE
  -Wl,--wrap=open_conn -Wl,--wrap=tls_read
  -Wl,--wrap=tls_write_all -Wl,--wrap=tls_close)
apeget_test_entry(test_download_cap DOWNLOAD_CAP_TEST_EXE)
add_test(NAME download_cap_check COMMAND "${DOWNLOAD_CAP_TEST_EXE}")
set_tests_properties(download_cap_check PROPERTIES TIMEOUT 30)

# side-file temp files must not outlive a failed fetch (N10)
add_executable(test_routing_tmp ${CMAKE_SOURCE_DIR}/src/test/ci/test_routing_tmp.c)
target_link_libraries(test_routing_tmp PRIVATE
  -Wl,--start-group ${APESRC_LIBS} -Wl,--end-group)
target_link_options(test_routing_tmp PRIVATE -Wl,--wrap=http_get_hdr_prog)
apeget_test_entry(test_routing_tmp ROUTING_TMP_TEST_EXE)
add_test(NAME routing_tmp_check COMMAND "${ROUTING_TMP_TEST_EXE}")
set_tests_properties(routing_tmp_check PROPERTIES TIMEOUT 30)

# URL/authority/framing/proxy wire probes (N03, N05, N06, N12)
add_executable(test_http_wire ${CMAKE_SOURCE_DIR}/src/test/ci/test_http_wire.c)
target_link_libraries(test_http_wire PRIVATE
  -Wl,--start-group ${APESRC_LIBS} -Wl,--end-group)
target_link_options(test_http_wire PRIVATE
  -Wl,--wrap=tls_connect -Wl,--wrap=tls_tcp_connect
  -Wl,--wrap=tls_write_all -Wl,--wrap=tls_read -Wl,--wrap=tls_close)
apeget_test_entry(test_http_wire HTTP_WIRE_TEST_EXE)
add_test(NAME http_wire_check COMMAND "${HTTP_WIRE_TEST_EXE}")
set_tests_properties(http_wire_check PROPERTIES TIMEOUT 30)

# one deadline across resolve+connect+handshake (N04)
add_executable(test_tls_deadline ${CMAKE_SOURCE_DIR}/src/test/ci/test_tls_deadline.c)
target_link_libraries(test_tls_deadline PRIVATE
  -Wl,--start-group ${APESRC_LIBS} -Wl,--end-group)
target_link_options(test_tls_deadline PRIVATE
  -Wl,--wrap=getaddrinfo -Wl,--wrap=connect -Wl,--wrap=poll)
apeget_test_entry(test_tls_deadline TLS_DEADLINE_TEST_EXE)
add_test(NAME tls_deadline_check
  COMMAND "${TLS_DEADLINE_TEST_EXE}"
    "${CMAKE_SOURCE_DIR}/src/test/ci/tls-dates/ca.pem")
set_tests_properties(tls_deadline_check PROPERTIES TIMEOUT 30)

# release-listing pagination and publication policy (N13)
add_executable(test_release_pages ${CMAKE_SOURCE_DIR}/src/test/ci/test_release_pages.c)
target_link_libraries(test_release_pages PRIVATE
  -Wl,--start-group ${APESRC_LIBS} -Wl,--end-group)
target_link_options(test_release_pages PRIVATE -Wl,--wrap=http_get_hdr)
apeget_test_entry(test_release_pages RELEASE_PAGES_TEST_EXE)
add_test(NAME release_pages_check COMMAND "${RELEASE_PAGES_TEST_EXE}")
set_tests_properties(release_pages_check PROPERTIES TIMEOUT 30)

add_executable(test_proc_run ${CMAKE_SOURCE_DIR}/src/test/ci/test_proc_run.c)
target_link_libraries(test_proc_run PRIVATE m_proc)
apeget_test_entry(test_proc_run PROC_RUN_TEST_EXE)
add_test(NAME proc_run_check COMMAND "${PROC_RUN_TEST_EXE}")
set_tests_properties(proc_run_check PROPERTIES TIMEOUT 30)

add_executable(test_appimage_icon ${CMAKE_SOURCE_DIR}/src/test/ci/test_appimage_icon.c)
target_link_libraries(test_appimage_icon PRIVATE m_pipeline m_ui m_path m_fs)
apeget_test_entry(test_appimage_icon APPIMAGE_ICON_TEST_EXE)
add_test(NAME appimage_icon COMMAND "${APPIMAGE_ICON_TEST_EXE}")
set_tests_properties(appimage_icon PROPERTIES TIMEOUT 120 SKIP_RETURN_CODE 77)

add_executable(test_source_lookup ${CMAKE_SOURCE_DIR}/src/test/ci/test_source_lookup.c)
target_link_libraries(test_source_lookup PRIVATE m_pipeline m_ui m_path)
apeget_test_entry(test_source_lookup SOURCE_LOOKUP_TEST_EXE)
add_test(NAME source_search_failure COMMAND "${SOURCE_LOOKUP_TEST_EXE}" failed tool)
add_test(NAME source_probe_failure COMMAND "${SOURCE_LOOKUP_TEST_EXE}" failed owner/tool)
set_tests_properties(source_search_failure source_probe_failure PROPERTIES
  PASS_REGULAR_EXPRESSION "one or more providers failed")
add_test(NAME source_search_missing COMMAND "${SOURCE_LOOKUP_TEST_EXE}" missing tool)
set_tests_properties(source_search_missing PROPERTIES
  PASS_REGULAR_EXPRESSION "No repository matching 'tool'")
add_test(NAME source_probe_missing COMMAND "${SOURCE_LOOKUP_TEST_EXE}" missing owner/tool)
set_tests_properties(source_probe_missing PROPERTIES
  PASS_REGULAR_EXPRESSION "No repository with a published release matching 'owner/tool'")

add_executable(test_platform ${CMAKE_SOURCE_DIR}/src/test/ci/test_platform.c)
target_link_libraries(test_platform PRIVATE m_platform m_fs m_path)
target_link_options(test_platform PRIVATE -Wl,--wrap=uname)
apeget_test_entry(test_platform PLATFORM_TEST_EXE)
add_test(NAME platform_description COMMAND "${PLATFORM_TEST_EXE}")
add_test(NAME platform_description_without_kernel
         COMMAND "${PLATFORM_TEST_EXE}" no-kernel)
add_test(NAME platform_detection COMMAND "${PLATFORM_TEST_EXE}" detect)
add_test(NAME platform_path COMMAND "${PLATFORM_TEST_EXE}" path)

add_test(NAME deps_graph_check
         COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/check_deps_graph.py
                 ${CMAKE_SOURCE_DIR}/src/main/deps.mk)
add_test(NAME deps_graph_selftest
         COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/test_deps_graph.py)
add_test(NAME free_order_check
         COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/check_free_order.py
                 ${CMAKE_SOURCE_DIR}/src/main)
add_test(NAME provenance_check
         COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/check_provenance.py)
add_test(NAME smoke_help
         COMMAND ${CMAKE_COMMAND}
           -Dexe=${APEGET_TEST_EXE}
           -P ${CMAKE_SOURCE_DIR}/src/test/ci/test_help.cmake)
add_test(NAME completions_check
         COMMAND ${CMAKE_COMMAND}
           -Dexe=${APEGET_TEST_EXE}
           -Dsrcdir=${CMAKE_SOURCE_DIR}
           -P ${CMAKE_SOURCE_DIR}/src/test/ci/test_completions.cmake)
add_test(NAME completions_pty_check
         COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/test_completions_pty.py
                 ${APEGET_TEST_EXE})
add_test(NAME portable_notice_pty_check
         COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/test_portable_notice_pty.py
                 ${APEGET_TEST_EXE})

# delta round-trip: vendored xdelta3 encoder (test-only build; never
# linked into the product) -> product decode path (xdelta_apply_fd).
add_library(xdelta3enc STATIC ${CMAKE_SOURCE_DIR}/vendor/xdelta3/xdelta3.c)
target_include_directories(xdelta3enc PUBLIC ${CMAKE_SOURCE_DIR}/vendor/xdelta3)
target_compile_options(xdelta3enc PRIVATE -w
  -include ${CMAKE_SOURCE_DIR}/toolchain/xdelta3_enctest.h)
add_executable(rt_xdelta_enc ${CMAKE_SOURCE_DIR}/src/test/ci/test_delta_rt_enc.c)
target_link_libraries(rt_xdelta_enc PRIVATE xdelta3enc)
target_compile_options(rt_xdelta_enc PRIVATE -w
  -include ${CMAKE_SOURCE_DIR}/toolchain/xdelta3_enctest.h)
add_executable(rt_xdelta_dec ${CMAKE_SOURCE_DIR}/src/test/ci/test_delta_rt_dec.c)
target_link_libraries(rt_xdelta_dec PRIVATE m_pipeline)
apeget_test_entry(rt_xdelta_enc DELTA_ENC_TEST_EXE)
apeget_test_entry(rt_xdelta_dec DELTA_DEC_TEST_EXE)
add_test(NAME delta_roundtrip
         COMMAND ${CMAKE_COMMAND}
           -DENC=${DELTA_ENC_TEST_EXE}
           -DDEC=${DELTA_DEC_TEST_EXE}
           -P ${CMAKE_SOURCE_DIR}/src/test/ci/test_delta_roundtrip.cmake)

# trailing bytes at the 4096-byte input boundary must be refused (P11)
add_executable(rt_xz_tail ${CMAKE_SOURCE_DIR}/src/test/ci/test_xz_tail_dec.c)
target_link_libraries(rt_xz_tail PRIVATE m_pipeline)
apeget_test_entry(rt_xz_tail XZ_TAIL_TEST_EXE)
add_test(NAME xz_tail_check
  COMMAND ${PYTHON3} ${CMAKE_SOURCE_DIR}/src/test/ci/test_xz_tail.py
    --driver "${XZ_TAIL_TEST_EXE}")
set_tests_properties(xz_tail_check PROPERTIES TIMEOUT 120)
