cmake_minimum_required(VERSION 3.20)
project(MusicCat VERSION 0.5.33
    DESCRIPTION "macOS Apple Music recorder with optional MIDI and MusicXML transcription"
    LANGUAGES CXX OBJCXX
)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_OBJCXX_STANDARD 20)
set(CMAKE_OBJCXX_STANDARD_REQUIRED ON)

set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS src/apple_music.js src/playlist.py src/playlist_supervisor.py src/midi_input.py)
file(READ src/apple_music.js MCAT_MUSIC_JS)
file(READ src/playlist.py MCAT_PLAYLIST_PY)
file(READ src/midi_input.py MCAT_MIDI_INPUT_PY)
# The installed controller has no adjacent Python modules.
string(REPLACE "from midi_input import prepare_midi_audio" "${MCAT_MIDI_INPUT_PY}" MCAT_PLAYLIST_PY "${MCAT_PLAYLIST_PY}")
file(READ src/playlist_supervisor.py MCAT_SUPERVISOR_PY)
configure_file(src/scripts.hpp.in generated/scripts.hpp @ONLY)

add_library(musiccat_core STATIC
    src/musiccat.cpp
    src/command.cpp
    src/snapshot_reader.cpp
    src/musiccat.hpp
    src/album.mm
)
target_include_directories(musiccat_core PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/src)
target_include_directories(musiccat_core PRIVATE ${CMAKE_CURRENT_BINARY_DIR}/generated)
target_link_libraries(musiccat_core PRIVATE "-framework AudioToolbox" "-framework Foundation" "-framework AppKit" "-framework CoreGraphics")
set_source_files_properties(src/album.mm PROPERTIES COMPILE_OPTIONS "-fobjc-arc")
target_compile_options(musiccat_core PRIVATE -Wall -Wextra -Wpedantic)

add_executable(MusicCat main.cpp)
target_link_libraries(MusicCat PRIVATE musiccat_core)
set_target_properties(MusicCat PROPERTIES OUTPUT_NAME mcat)

include(CTest)
if(BUILD_TESTING)
    add_executable(musiccat_command_tests tests/command_tests.cpp)
    target_link_libraries(musiccat_command_tests PRIVATE musiccat_core)
    add_test(NAME musiccat_command_tests COMMAND musiccat_command_tests)

    add_library(musiccat_delayed_exit_fixture OBJECT src/command.cpp)
    target_include_directories(musiccat_delayed_exit_fixture PUBLIC src)
    target_compile_definitions(musiccat_delayed_exit_fixture PRIVATE waitpid=mcat_test_waitpid)
    add_executable(musiccat_delayed_exit_tests tests/delayed_exit_tests.cpp)
    target_link_libraries(musiccat_delayed_exit_tests PRIVATE musiccat_delayed_exit_fixture)
    add_test(NAME musiccat_delayed_exit_tests COMMAND musiccat_delayed_exit_tests)

    add_executable(musiccat_state_tests tests/state_machine_tests.cpp)
    target_link_libraries(musiccat_state_tests PRIVATE musiccat_core)
    target_compile_options(musiccat_state_tests PRIVATE -Wall -Wextra -Wpedantic)
    add_test(NAME musiccat_state_tests COMMAND musiccat_state_tests)

    add_executable(musiccat_processor_tests tests/processor_tests.cpp)
    target_link_libraries(musiccat_processor_tests PRIVATE musiccat_core)
    target_compile_options(musiccat_processor_tests PRIVATE -Wall -Wextra -Wpedantic)
    add_test(NAME musiccat_processor_tests COMMAND musiccat_processor_tests)
    find_package(Python3 REQUIRED COMPONENTS Interpreter)
    add_test(NAME musiccat_midi_input_tests COMMAND ${Python3_EXECUTABLE} -B ${CMAKE_CURRENT_SOURCE_DIR}/tests/midi_input_tests.py)
    add_test(NAME musiccat_library_web_tests COMMAND ${Python3_EXECUTABLE} -B ${CMAKE_CURRENT_SOURCE_DIR}/tests/library_web_tests.py)
    set_tests_properties(musiccat_library_web_tests PROPERTIES SKIP_RETURN_CODE 77)
    add_test(NAME musiccat_playlist_tests COMMAND ${Python3_EXECUTABLE} -B ${CMAKE_CURRENT_SOURCE_DIR}/tests/playlist_tests.py)
    add_test(NAME musiccat_playlist_longrun_tests COMMAND ${Python3_EXECUTABLE} -B ${CMAKE_CURRENT_SOURCE_DIR}/tests/playlist_longrun_tests.py)
    add_test(NAME musiccat_playlist_cli_tests COMMAND ${Python3_EXECUTABLE} -B
        ${CMAKE_CURRENT_SOURCE_DIR}/tests/playlist_cli_tests.py $<TARGET_FILE:MusicCat>)
    add_test(NAME musiccat_download_dialog_tests COMMAND /usr/bin/osascript -l JavaScript
        ${CMAKE_CURRENT_SOURCE_DIR}/tests/download_dialogs.js ${CMAKE_CURRENT_SOURCE_DIR}/src/apple_music.js)
endif()

install(TARGETS MusicCat RUNTIME DESTINATION bin)
