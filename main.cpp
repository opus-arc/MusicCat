#include "src/musiccat.hpp"

#include <cstdlib>
#include <charconv>
#include <string_view>
#include <sys/stat.h>
#include <fcntl.h>
#include <csignal>
#include <exception>
#include <getopt.h>
#include <iostream>
#include <sysexits.h>
#include <optional>
#include <string>

namespace {

enum class Action {
    none, help, help_zh, help_ja, version, record, midi_only, record_once, output, device,
    status, models, list_devices, test, log
};

struct CliOptions {
    Action action = Action::none;
    std::optional<std::string> value;
    std::optional<std::string> playlist;
    std::optional<int> batch_size;
    std::optional<std::string> quality;
    std::optional<std::string> midi_input;
    std::optional<std::string> midi_eq;
};

int positive_number(std::string_view input) {
    int n = 0;
    auto [end, error] = std::from_chars(input.data(), input.data() + input.size(), n);
    if (error != std::errc{} || end != input.data() + input.size() || n < 1)
        throw std::runtime_error("expected a positive integer");
    return n;
}

bool select_action(CliOptions& options, Action action,
                   std::optional<std::string> value = std::nullopt) {
    if (options.action != Action::none) return false;
    options.action = action;
    options.value = std::move(value);
    return true;
}

bool persistent_id(std::string_view value) {
    return value.size() == 16 && value.find_first_not_of("0123456789ABCDEFabcdef") == std::string_view::npos;
}

std::filesystem::path capture_directory(const musiccat::Config& config, const std::string& source,
                                        const std::string& track) {
    if (!persistent_id(source) || !persistent_id(track)) throw std::runtime_error("invalid capture identity");
    const auto suffix = config.mode == musiccat::RecordingMode::midi_only ? "-m.captures" : "-r.captures";
    const auto path = std::filesystem::canonical(config.output) / ".mcat-queues" / (source + suffix) / track;
    if (std::filesystem::weakly_canonical(path) != path) throw std::runtime_error("unexpected capture directory");
    return path;
}

int cli_entry(int argc, char* argv[]) {
    CliOptions options;
    if (argc == 6 && std::string_view(argv[1]) == "--finish-capture") {
        const std::string_view mode = argv[2];
        if (mode != "m" && mode != "r") throw std::runtime_error("invalid processing mode");
        musiccat::Config config{argv[4], {}, mode == "m" ? musiccat::RecordingMode::midi_only : musiccat::RecordingMode::archive};
        musiccat::Logger logger(musiccat::log_path());
        const auto result = musiccat::finish_checked_capture(config, capture_directory(config, argv[5], argv[3]), argv[3], logger);
        return result == musiccat::CaptureResult::no_midi_notes ? EX_DATAERR : EXIT_SUCCESS;
    }
    if (argc >= 7 && argc <= 9 && std::string_view(argv[1]) == "--playlist-worker") {
        const std::string_view mode = argv[2], id = argv[3];
        const int fd = positive_number(argv[4]);
        struct stat s{};
        if ((mode != "m" && mode != "r") || !persistent_id(id) ||
            fd <= 2 || fstat(fd, &s) != 0 || !S_ISFIFO(s.st_mode))
            throw std::runtime_error("invalid playlist worker arguments");
        if (fcntl(fd, F_SETFD, FD_CLOEXEC) == -1) throw std::runtime_error("cannot configure playlist pipe");
        std::signal(SIGPIPE, SIG_IGN);
        musiccat::Config config{argv[5], argv[6], mode == "m" ? musiccat::RecordingMode::midi_only : musiccat::RecordingMode::archive};
        musiccat::Logger logger(musiccat::log_path());
        const auto checkpoint = argc == 9 ? capture_directory(config, argv[8], argv[3]) : std::filesystem::path{};
        return musiccat::run_service(config, logger, true, std::string(id), fd, argc >= 8 ? argv[7] : "", checkpoint)
            ? EXIT_SUCCESS : EX_TEMPFAIL;
    }

    // Compatibility with the original command-shaped interface.
    if (argc == 2) {
        const std::string legacy = argv[1];
        if (legacy == "ready") options.action = Action::record;
        else if (legacy == "log") options.action = Action::log;
        else if (legacy == "help") options.action = Action::help;
        else if (legacy == "zh") options.action = Action::help_zh;
        else if (legacy == "ja" || legacy == "japan") options.action = Action::help_ja;
    }

    if (options.action == Action::none) {
        enum LongOnly { help_zh = 1000, help_ja, list_devices, record_once, models, batch_size, quality, midi_input, midi_eq };
        static const option long_options[] = {
            {"help", no_argument, nullptr, 'h'},
            {"version", no_argument, nullptr, 'v'},
            {"record", no_argument, nullptr, 'r'},
            {"midi-only", no_argument, nullptr, 'm'},
            {"playlist", required_argument, nullptr, 'p'},
            {"buffer-size", required_argument, nullptr, batch_size},
            {"batch-size", required_argument, nullptr, batch_size},
            {"download-quality", required_argument, nullptr, quality},
            {"midi-input", required_argument, nullptr, midi_input},
            {"midi-eq", required_argument, nullptr, midi_eq},
            {"record-once", no_argument, nullptr, record_once},
            {"output", required_argument, nullptr, 'o'},
            {"device", required_argument, nullptr, 'd'},
            {"status", no_argument, nullptr, 's'},
            {"test", no_argument, nullptr, 't'},
            {"log", no_argument, nullptr, 'l'},
            {"zh", no_argument, nullptr, help_zh},
            {"ja", no_argument, nullptr, help_ja},
            {"list-devices", no_argument, nullptr, list_devices},
            {"models", no_argument, nullptr, models},
            {nullptr, 0, nullptr, 0}
        };

        opterr = 0;
        int option = 0;
        while ((option = getopt_long(argc, argv, "hvrmp:o:d:stl", long_options, nullptr)) != -1) {
            bool selected = false;
            switch (option) {
                case 'p':
                    if (options.playlist) throw std::runtime_error("duplicate --playlist");
                    options.playlist = optarg;
                    continue;
                case batch_size:
                    if (options.batch_size) throw std::runtime_error("duplicate buffer size");
                    options.batch_size = positive_number(optarg);
                    continue;
                case quality:
                    if (options.quality) throw std::runtime_error("duplicate --download-quality");
                    options.quality = optarg;
                    if (*options.quality != "system" && *options.quality != "aac" &&
                        *options.quality != "lossless" && *options.quality != "hi-res")
                        throw std::runtime_error("--download-quality expects system, aac, lossless or hi-res");
                    continue;
                case 'h': selected = select_action(options, Action::help); break;
                case midi_input:
                    if (options.midi_input) throw std::runtime_error("duplicate --midi-input");
                    options.midi_input = optarg;
                    if (*options.midi_input != "auto" && *options.midi_input != "stereo" && *options.midi_input != "center")
                        throw std::runtime_error("--midi-input expects auto, stereo or center");
                    continue;
                case midi_eq:
                    if (options.midi_eq) throw std::runtime_error("duplicate --midi-eq");
                    options.midi_eq = optarg;
                    continue;
                case 'v': selected = select_action(options, Action::version); break;
                case 'r': selected = select_action(options, Action::record); break;
                case 'm': selected = select_action(options, Action::midi_only); break;
                case record_once: selected = select_action(options, Action::record_once); break;
                case 'o': selected = select_action(options, Action::output, optarg); break;
                case 'd': selected = select_action(options, Action::device, optarg); break;
                case 's': selected = select_action(options, Action::status); break;
                case 't': selected = select_action(options, Action::test); break;
                case 'l': selected = select_action(options, Action::log); break;
                case help_zh: selected = select_action(options, Action::help_zh); break;
                case help_ja: selected = select_action(options, Action::help_ja); break;
                case list_devices: selected = select_action(options, Action::list_devices); break;
                case models: selected = select_action(options, Action::models); break;
                default:
                    std::cerr << "mcat: unknown or incomplete command\n";
                    return EXIT_FAILURE;
            }
            if (!selected) {
                std::cerr << "mcat: specify exactly one command per invocation\n";
                return EXIT_FAILURE;
            }
        }
        if (options.playlist && options.action == Action::none) {
            options.action = Action::midi_only;
            if (!options.quality) options.quality = "aac";
        }
        const bool recording = options.action == Action::record || options.action == Action::midi_only;
        if (recording && !options.playlist && optind + 1 == argc) options.playlist = argv[optind++];
        if (options.playlist && options.playlist->empty()) throw std::runtime_error("expected a nonempty playlist name");
        if (options.playlist && !recording) throw std::runtime_error("a playlist can only be used for recording");
        if ((options.batch_size || options.quality) && !options.playlist)
            throw std::runtime_error("download options require a playlist");
        if ((options.midi_input || options.midi_eq) && !recording && options.action != Action::record_once)
            throw std::runtime_error("MIDI input options require a recording command");
        if (optind != argc) {
            std::cerr << "mcat: unexpected positional argument: " << argv[optind] << '\n';
            return EXIT_FAILURE;
        }
    }

    if (options.action == Action::none) {
        musiccat::print_logo_and_version();
        return EXIT_FAILURE;
    }
    if (options.action == Action::help) {
        musiccat::print_help();
        return EXIT_SUCCESS;
    }
    if (options.action == Action::help_zh) {
        musiccat::print_help_zh();
        return EXIT_SUCCESS;
    }
    if (options.action == Action::help_ja) {
        musiccat::print_help_ja();
        return EXIT_SUCCESS;
    }
    if (options.action == Action::version) {
        musiccat::print_logo_and_version();
        return EXIT_SUCCESS;
    }

    musiccat::configure_midi_input(options.midi_input, options.midi_eq);
    musiccat::Config config = musiccat::load_config();
    musiccat::Logger logger(musiccat::log_path());
    switch (options.action) {
        case Action::midi_only:
            config.mode = musiccat::RecordingMode::midi_only;
            [[fallthrough]];
        case Action::record:
            if (options.playlist) musiccat::run_playlist(config, logger, *options.playlist, options.batch_size.value_or(10), options.quality.value_or("system"));
            else musiccat::run_service(config, logger, false);
            break;
        case Action::record_once:
            musiccat::run_service(config, logger, true);
            break;
        case Action::output:
            config.output = *options.value;
            musiccat::save_config(config);
            std::cout << "Output: " << config.output << '\n';
            break;
        case Action::device:
            config.device = *options.value;
            musiccat::save_config(config);
            std::cout << "Device: " << config.device << '\n';
            break;
        case Action::status:
            musiccat::print_status(config);
            break;
        case Action::models:
            musiccat::print_model_status();
            break;
        case Action::list_devices:
            musiccat::list_audio_devices();
            break;
        case Action::test:
            musiccat::run_diagnostics(config, logger);
            break;
        case Action::log:
            logger.print_tail();
            break;
        default:
            return EXIT_FAILURE;
    }
    return EXIT_SUCCESS;
}

} // namespace

int main(int argc, char* argv[]) {
    try {
        return cli_entry(argc, argv);
    } catch (const musiccat::ClippedCapture& error) {
        std::cerr << "mcat: rejected capture: " << error.what() << '\n';
        return EX_IOERR;
    } catch (const musiccat::SilentCapture& error) {
        std::cerr << "mcat: rejected capture: " << error.what() << '\n';
        return EX_NOINPUT;
    } catch (const std::exception& error) {
        std::cerr << "mcat: " << error.what() << '\n';
        return EXIT_FAILURE;
    } catch (...) {
        std::cerr << "mcat: unknown fatal error.\n";
        return EXIT_FAILURE;
    }
}
