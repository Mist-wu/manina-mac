cmake_minimum_required(VERSION 3.16)
project(ManinaReceiver C CXX)
include(FetchContent)
FetchContent_Declare(ux URL https://codeload.github.com/FDH2/UxPlay/tar.gz/dcbeb072d537521037d9a3f99e9ce00cf0a93b71
    URL_HASH SHA256=fbcdaa2949661a2d96b0d94b84390bc691c2fe64bf9d8579b5a8c3c76ec72e38 DOWNLOAD_EXTRACT_TIMESTAMP TRUE
    SOURCE_SUBDIR manina-no-root-cmake
    PATCH_COMMAND patch -p1 -i ${CMAKE_CURRENT_SOURCE_DIR}/peer.patch)
FetchContent_MakeAvailable(ux)
add_compile_definitions(EXTERNAL_DNS_SD UXPLAY_HAVE_APPLE_P2P)
foreach(dir dns_sd llhttp playfair fairplay_v2)
    add_subdirectory(${ux_SOURCE_DIR}/lib/${dir} ${CMAKE_BINARY_DIR}/${dir})
endforeach()
add_subdirectory(${ux_SOURCE_DIR}/lib ${CMAKE_BINARY_DIR}/raop)
add_executable(receiver receiver.c)
target_include_directories(receiver PRIVATE ${ux_SOURCE_DIR}/lib)
target_link_libraries(receiver PRIVATE airplay)
