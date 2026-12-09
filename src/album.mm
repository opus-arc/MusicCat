#include "album.hpp"

#import <Foundation/Foundation.h>
#import <AppKit/AppKit.h>
#include <CommonCrypto/CommonDigest.h>
#include <algorithm>
#include <array>
#include <cmath>
#include <fcntl.h>
#include <fstream>
#include <iomanip>
#include <sstream>
#include <stdexcept>
#include <sys/file.h>
#include <unistd.h>

namespace musiccat {
namespace fs = std::filesystem;
namespace {

NSString* ns(const std::string& value) {
    NSString* string = [NSString stringWithUTF8String:value.c_str()];
    return string ? string : @"";
}

NSData* json_data(id object) {
    NSError* error = nil;
    NSData* data = [NSJSONSerialization dataWithJSONObject:object
        options:NSJSONWritingPrettyPrinted | NSJSONWritingSortedKeys error:&error];
    if (!data) throw std::runtime_error(error.localizedDescription.UTF8String);
    return data;
}

NSDictionary* parse(NSData* data) {
    if (!data) return nil;
    id object = [NSJSONSerialization JSONObjectWithData:data options:NSJSONReadingMutableContainers error:nullptr];
    return [object isKindOfClass:NSDictionary.class] ? object : nil;
}

void write_atomic(const fs::path& file, NSData* data) {
    NSError* error = nil;
    if (![data writeToFile:ns(file.string()) options:NSDataWritingAtomic error:&error])
        throw std::runtime_error("write " + file.string() + ": " + error.localizedDescription.UTF8String);
}

class AlbumLock {
public:
    explicit AlbumLock(const fs::path& path) {
        fd_ = open(path.c_str(), O_CREAT | O_RDWR | O_CLOEXEC, 0600);
        if (fd_ < 0) throw std::system_error(errno, std::generic_category(), "open album lock");
        if (flock(fd_, LOCK_EX) < 0) {
            const int error = errno;
            close(fd_);
            throw std::system_error(error, std::generic_category(), "lock album");
        }
    }
    ~AlbumLock() { close(fd_); }
    AlbumLock(const AlbumLock&) = delete;
    AlbumLock& operator=(const AlbumLock&) = delete;
private:
    int fd_;
};

std::string digest_file(const fs::path& file) {
    std::ifstream in(file, std::ios::binary);
    if (!in) throw std::runtime_error("cannot read " + file.string());
    CC_SHA256_CTX state;
    CC_SHA256_Init(&state);
    std::array<char, 65536> buffer;
    while (in.read(buffer.data(), buffer.size()) || in.gcount() > 0)
        CC_SHA256_Update(&state, buffer.data(), static_cast<CC_LONG>(in.gcount()));
    if (in.bad()) throw std::runtime_error("cannot hash " + file.string());
    std::array<unsigned char, CC_SHA256_DIGEST_LENGTH> digest;
    CC_SHA256_Final(digest.data(), &state);
    std::ostringstream out;
    for (auto byte : digest) out << std::hex << std::setw(2) << std::setfill('0') << int(byte);
    return out.str();
}

NSDictionary* load_index(const fs::path& path) {
    NSDictionary* doc = parse([NSData dataWithContentsOfFile:ns(path.string())]);
    if (![doc[@"schema"] isEqual:@1] || ![doc[@"tracks"] isKindOfClass:NSDictionary.class]) return nil;
    for (NSDictionary* track in [doc[@"tracks"] allValues]) {
        if (![track isKindOfClass:NSDictionary.class] ||
            ![track[@"metadata"] isKindOfClass:NSDictionary.class] ||
            (track[@"takes"] && ![track[@"takes"] isKindOfClass:NSArray.class]) ||
            (track[@"alternatePersistentIDs"] && ![track[@"alternatePersistentIDs"] isKindOfClass:NSArray.class]))
            return nil;
    }
    return doc;
}

NSString* collection_id(NSDictionary* catalog) {
    if (![catalog isKindOfClass:NSDictionary.class]) return nil;
    id value = catalog[@"collectionId"];
    NSString* text = [value isKindOfClass:NSNumber.class] ? [value stringValue] : value;
    if (![text isKindOfClass:NSString.class] || !text.length || text.length > 20 || [text hasPrefix:@"0"])
        return nil;
    NSCharacterSet* invalid = [[NSCharacterSet characterSetWithCharactersInString:@"0123456789"] invertedSet];
    return [text rangeOfCharacterFromSet:invalid].location == NSNotFound ? text : nil;
}

NSDictionary* current_index(const fs::path& visible, const fs::path& mirror) {
    NSDictionary* current = load_index(visible);
    NSDictionary* backup = load_index(mirror);
    if (!current) return backup;
    if (!backup || [current isEqual:backup]) return current;
    const bool different_store = current[@"catalogAlbumID"] && backup[@"catalogAlbumID"] &&
        ![current[@"catalogAlbumID"] isEqual:backup[@"catalogAlbumID"]];
    if (different_store || ![current[@"album"] isEqual:backup[@"album"]]) {
        // The visible folder is authoritative. Retain the displaced index before a repair writes its mirror.
        const auto displaced = mirror.parent_path() / (digest_file(mirror) + ".damaged.json");
        fs::copy_file(mirror, displaced, fs::copy_options::skip_existing);
        return current;
    }
    NSMutableDictionary* merged = [current mutableCopy];
    for (NSString* field in @[@"catalogAlbumID", @"folderAlbumArtist"]) {
        if (!merged[field] && backup[field]) merged[field] = backup[field];
    }
    NSMutableDictionary* tracks = [current[@"tracks"] mutableCopy];
    for (NSString* key in backup[@"tracks"]) {
        NSDictionary* saved = backup[@"tracks"][key];
        if (!tracks[key]) {
            tracks[key] = saved;
            continue;
        }
        NSMutableDictionary* track = [saved mutableCopy];
        [track addEntriesFromDictionary:tracks[key]];
        NSMutableOrderedSet* takes = [NSMutableOrderedSet orderedSetWithArray:saved[@"takes"] ? saved[@"takes"] : @[]];
        [takes addObjectsFromArray:tracks[key][@"takes"] ? tracks[key][@"takes"] : @[]];
        if (takes.count) track[@"takes"] = takes.array;
        NSMutableOrderedSet* aliases = [NSMutableOrderedSet orderedSetWithArray:saved[@"alternatePersistentIDs"] ? saved[@"alternatePersistentIDs"] : @[]];
        [aliases addObjectsFromArray:tracks[key][@"alternatePersistentIDs"] ? tracks[key][@"alternatePersistentIDs"] : @[]];
        if (aliases.count) track[@"alternatePersistentIDs"] = aliases.array;
        tracks[key] = track;
    }
    merged[@"tracks"] = tracks;
    return merged;
}

void merge_track(NSMutableDictionary* tracks, NSString* key, NSDictionary* metadata) {
    if (!key.length) return;
    NSMutableDictionary* track = [NSMutableDictionary dictionaryWithDictionary:tracks[key] ? tracks[key] : @{}];
    NSMutableDictionary* tags = [NSMutableDictionary dictionaryWithDictionary:track[@"metadata"] ? track[@"metadata"] : @{}];
    [tags addEntriesFromDictionary:metadata];
    track[@"metadata"] = tags;
    tracks[key] = track;
}

bool shared_release(NSDictionary* doc, NSString* title, NSString* store, NSString* artist) {
    if (!doc) return true;
    if (store && [doc[@"catalogAlbumID"] isKindOfClass:NSString.class])
        return [doc[@"catalogAlbumID"] isEqual:store];
    if (doc[@"album"] && ![title isEqual:doc[@"album"]]) return false;
    NSMutableSet* known_ids = [NSMutableSet set];
    NSMutableSet* known_artists = [NSMutableSet set];
    if ([doc[@"folderAlbumArtist"] isKindOfClass:NSString.class]) [known_artists addObject:doc[@"folderAlbumArtist"]];
    // Metadata-only peer rows can include another edition with the same title.
    for (NSDictionary* track in [doc[@"tracks"] allValues]) {
        if (![track[@"takes"] count]) continue;
        NSString* ident = collection_id(track[@"catalog"]);
        if (ident) [known_ids addObject:ident];
        NSString* credited = track[@"metadata"][@"albumArtist"];
        if ([credited isKindOfClass:NSString.class] && credited.length) [known_artists addObject:credited];
    }
    if (store && known_ids.count) return known_ids.count == 1 && [known_ids containsObject:store];
    if (artist.length) for (NSString* credited in known_artists)
        if ([credited caseInsensitiveCompare:artist] != NSOrderedSame) return false;
    return true;
}
}

bool set_native_folder_icon(const fs::path& folder, const fs::path& cover) {
    @autoreleasepool {
        @try {
            NS_VALID_UNTIL_END_OF_SCOPE NSImage* source = [[NSImage alloc] initWithContentsOfFile:ns(cover.string())];
            CGImageRef original = [source CGImageForProposedRect:nullptr context:nil hints:nil];
            if (!original) return false;
            // IconServices accepts a square bitmap at a standard icon size.
            // Give non-square art transparent margins and keep the original JPEG.
            constexpr size_t side = 512;
            const auto width = CGImageGetWidth(original), height = CGImageGetHeight(original);
            if (!width || !height) return false;
            const CGFloat scale = CGFloat(side) / std::max(width, height);
            const CGFloat w = width * scale, h = height * scale;
            CGColorSpaceRef colors = CGColorSpaceCreateWithName(kCGColorSpaceSRGB);
            if (!colors) return false;
            CGContextRef canvas = CGBitmapContextCreate(nullptr, side, side, 8, 0, colors, kCGImageAlphaPremultipliedLast);
            CGColorSpaceRelease(colors);
            if (!canvas) return false;
            CGContextClearRect(canvas, CGRectMake(0, 0, side, side));
            CGContextSetInterpolationQuality(canvas, kCGInterpolationHigh);
            CGContextDrawImage(canvas, CGRectMake((side - w) / 2, (side - h) / 2, w, h), original);
            CGImageRef pixels = CGBitmapContextCreateImage(canvas);
            CGContextRelease(canvas);
            if (!pixels) return false;
            NSImage* icon = [[NSImage alloc] initWithCGImage:pixels size:NSMakeSize(side, side)];
            CGImageRelease(pixels);
            return icon && [NSWorkspace.sharedWorkspace setIcon:icon forFile:ns(folder.string()) options:0];
        } @catch (NSException* exception) {
            return false;
        }
    }
}

std::string metadata_query(const Metadata& metadata) {
    @autoreleasepool {
        NSData* data = json_data(@{@"id": ns(metadata.id), @"title": ns(metadata.title), @"album": ns(metadata.album),
                                     @"path": ns(metadata.source_path), @"seconds": @(metadata.duration_seconds),
                                     @"disc": @(metadata.disc_number), @"track": @(metadata.track_number)});
        return std::string(static_cast<const char*>(data.bytes), data.length);
    }
}

namespace {
constexpr std::pair<const char*, std::string Metadata::*> capture_strings[] = {
    {"id", &Metadata::id}, {"title", &Metadata::title}, {"album", &Metadata::album},
    {"artist", &Metadata::artist}, {"albumArtist", &Metadata::album_artist},
    {"composer", &Metadata::composer}, {"genre", &Metadata::genre}, {"lyrics", &Metadata::lyrics},
    {"albumDetails", &Metadata::album_details_json}, {"catalogDetails", &Metadata::catalog_details_json}
};
constexpr std::pair<const char*, int Metadata::*> capture_numbers[] = {
    {"year", &Metadata::year}, {"track", &Metadata::track_number}, {"tracks", &Metadata::track_count},
    {"disc", &Metadata::disc_number}, {"discs", &Metadata::disc_count}, {"bpm", &Metadata::bpm}
};

NSDictionary* capture_file(const fs::path& file, const fs::path& directory) {
    if (file.parent_path() != directory || !fs::is_regular_file(fs::symlink_status(file)))
        throw std::runtime_error("invalid checked capture file");
    return @{@"name":ns(file.filename().string()), @"sha256":ns(digest_file(file))};
}

fs::path checked_file(const fs::path& directory, NSDictionary* entry) {
    NSString* name = [entry isKindOfClass:NSDictionary.class] ? entry[@"name"] : nil;
    if (![name isKindOfClass:NSString.class] || !name.length)
        throw std::runtime_error("missing checked capture filename");
    fs::path path = directory / name.UTF8String;
    if (path.parent_path() != directory || !fs::is_regular_file(fs::symlink_status(path)) ||
        ![ns(digest_file(path)) isEqual:entry[@"sha256"]])
        throw std::runtime_error("checked capture file or checksum mismatch");
    return path;
}
}

void save_checked_capture(const Config& config, const ProcessingJob& job, double trim, double duration) {
    @autoreleasepool {
        const auto work = job.raw_flac.parent_path();
        NSMutableDictionary* tags = [NSMutableDictionary dictionary];
        for (const auto& [key, field] : capture_strings) tags[ns(key)] = ns(job.metadata.*field);
        for (const auto& [key, field] : capture_numbers) tags[ns(key)] = @(job.metadata.*field);
        NSMutableDictionary* doc = [@{@"schema":@1, @"metadata":tags, @"seconds":@(job.metadata.duration_seconds),
            @"mode":config.mode == RecordingMode::midi_only ? @"m" : @"r",
            @"trim":@(trim), @"duration":@(duration), @"audio":capture_file(job.raw_flac, work)} mutableCopy];
        if (job.clipping_checked) doc[@"clippingCheckVersion"] = @1;
        if (job.artwork) doc[@"artwork"] = capture_file(*job.artwork, work);
        for (const char* key : {"MCAT_MIDI_INPUT", "MCAT_MIDI_EQ_CURVE"}) {
            if (const char* value = getenv(key)) doc[ns(key)] = ns(value);
        }
        write_atomic(work / "capture.json", json_data(doc));
        fs::create_directories(job.checkpoint.parent_path());
        // The supervisor may reclaim its scratch tree after an exit. Move the whole verified take
        // into the playlist's persistent queue in one operation before acknowledging the handoff.
        fs::rename(work, job.checkpoint);
    }
}

ProcessingJob load_checked_capture(const Config& config, const fs::path& directory,
                                   const std::string& ident, double& trim, double& duration) {
    @autoreleasepool {
        const auto manifest = directory / "capture.json";
        if (!fs::is_regular_file(fs::symlink_status(manifest))) throw std::runtime_error("missing checked capture");
        NSDictionary* doc = parse([NSData dataWithContentsOfFile:ns(manifest.string())]);
        NSDictionary* tags = doc[@"metadata"];
        NSString* mode = config.mode == RecordingMode::midi_only ? @"m" : @"r";
        if (![doc[@"schema"] isEqual:@1] || ![doc[@"mode"] isEqual:mode] ||
            ![tags isKindOfClass:NSDictionary.class] || ![tags[@"id"] isEqual:ns(ident)])
            throw std::runtime_error("checked capture identity mismatch");
        ProcessingJob job;
        for (const auto& [key, field] : capture_strings) {
            NSString* value = tags[ns(key)];
            if (![value isKindOfClass:NSString.class]) throw std::runtime_error("invalid capture metadata");
            job.metadata.*field = value.UTF8String;
        }
        for (const auto& [key, field] : capture_numbers) {
            NSNumber* value = tags[ns(key)];
            if (![value isKindOfClass:NSNumber.class]) throw std::runtime_error("invalid numeric capture metadata");
            job.metadata.*field = value.intValue;
        }
        for (NSString* key in @[@"seconds", @"trim", @"duration"]) {
            if (![doc[key] isKindOfClass:NSNumber.class]) throw std::runtime_error("missing checked capture timing");
        }
        job.metadata.duration_seconds = [doc[@"seconds"] doubleValue];
        trim = [doc[@"trim"] doubleValue];
        duration = [doc[@"duration"] doubleValue];
        if (!std::isfinite(trim) || trim < 0 || !std::isfinite(duration) || duration <= 0 ||
            !std::isfinite(job.metadata.duration_seconds) || job.metadata.duration_seconds <= 0)
            throw std::runtime_error("invalid checked capture timing");
        job.clipping_checked = [doc[@"clippingCheckVersion"] isEqual:@1];
        job.checkpoint = directory;
        job.raw_flac = checked_file(directory, doc[@"audio"]);
        if (doc[@"artwork"]) job.artwork = checked_file(directory, doc[@"artwork"]);
        for (const char* key : {"MCAT_MIDI_INPUT", "MCAT_MIDI_EQ_CURVE"}) {
            NSString* value = doc[ns(key)];
            if (value && ![value isKindOfClass:NSString.class]) throw std::runtime_error("invalid MIDI input setting");
            if (value) setenv(key, value.UTF8String, 1); else unsetenv(key);
        }
        return job;
    }
}

void remember_publication(const ProcessingJob& job, const char* role, const fs::path& staged,
                          const fs::path& destination, const std::string& input) {
    if (job.checkpoint.empty()) return;
    @autoreleasepool {
        write_atomic(job.checkpoint / (std::string(role) + ".publication.json"),
                     json_data(@{@"path":ns(destination.string()), @"sha256":ns(digest_file(staged)), @"input":ns(input)}));
    }
}

std::optional<PublishedFile> previous_publication(const ProcessingJob& job, const char* role, const fs::path& folder) {
    if (job.checkpoint.empty()) return std::nullopt;
    @autoreleasepool {
        const auto receipt = job.checkpoint / (std::string(role) + ".publication.json");
        NSDictionary* doc = parse([NSData dataWithContentsOfFile:ns(receipt.string())]);
        if (![doc[@"path"] isKindOfClass:NSString.class] || ![doc[@"input"] isKindOfClass:NSString.class])
            return std::nullopt;
        fs::path destination([doc[@"path"] UTF8String]);
        if (destination.parent_path() != folder || !fs::is_regular_file(fs::symlink_status(destination)) ||
            ![ns(digest_file(destination)) isEqual:doc[@"sha256"]]) return std::nullopt;
        return PublishedFile{destination, [doc[@"input"] UTF8String]};
    }
}

fs::path recording_album_folder(const Config& config, const Metadata& m) {
    @autoreleasepool {
        const auto library = config.output / "Mcat Library";
        const auto base = sanitize_component(m.album);
        NSString* title = ns(m.album);
        NSString* artist = ns(m.album_artist);
        NSString* store = collection_id(parse([ns(m.catalog_details_json) dataUsingEncoding:NSUTF8StringEncoding]));
        if (!store && !artist.length) return library / base;

        const auto index = config.output / ".mcat-index";
        fs::create_directories(index);
        const std::string label = store ? std::string(store.UTF8String) : sanitize_component(m.album_artist, 96);
        for (int number = 0; number < 10000; ++number) {
            const auto suffix = " [" + label + (number > 1 ? "-" + std::to_string(number) : "") + "]";
            const auto name = number ? sanitize_component(m.album, 180 - suffix.size()) + suffix : base;
            const auto folder = library / name;
            if (fs::is_symlink(folder) || (fs::exists(folder) && !fs::is_directory(folder))) continue;
            AlbumLock lock(index / (name + ".lock"));
            const auto visible = folder / "album.json";
            const auto mirror = index / (name + ".json");
            NSDictionary* doc = current_index(visible, mirror);
            if (!shared_release(doc, title, store, artist)) continue;
            // Let save_album retain damaged sidecars before rebuilding them.
            if (!doc && (fs::exists(visible) || fs::exists(mirror))) return folder;
            if ((store && !doc[@"catalogAlbumID"]) || (artist.length && !doc[@"folderAlbumArtist"])) {
                NSMutableDictionary* reserved = doc ? [doc mutableCopy] :
                    [@{@"schema":@1, @"album":title, @"folder":ns(name), @"tracks":@{}} mutableCopy];
                if (store) reserved[@"catalogAlbumID"] = store;
                if (artist.length && !reserved[@"folderAlbumArtist"]) reserved[@"folderAlbumArtist"] = artist;
                // Reserve the name before two concurrent conversions can publish different covers.
                write_atomic(mirror, json_data(reserved));
            }
            return folder;
        }
        throw std::runtime_error("cannot allocate an album folder for " + m.album);
    }
}

void save_album(const Config& config, const fs::path& album, const Metadata& m,
                const Artifacts& artifacts, bool artwork_expected, const std::string& midi_input) {
    @autoreleasepool {
        // Fingerprint the finished files, then serialize only the index merge under the lock.
        NSMutableDictionary* files = [NSMutableDictionary dictionary];
        for (const auto& [role, path] : artifacts) {
            const auto relative = path.lexically_relative(album);
            if (relative.empty() || *relative.begin() == "..") throw std::runtime_error("artifact outside its album");
            NSMutableDictionary* file = [@{@"path": ns(relative.generic_string()), @"size": @(fs::file_size(path)),
                                           @"sha256": ns(digest_file(path))} mutableCopy];
            if (role == "midi" && !midi_input.empty()) {
                file[@"input"] = parse([ns(midi_input) dataUsingEncoding:NSUTF8StringEncoding]);
            }
            files[ns(role)] = file;
        }
        const fs::path index = config.output / ".mcat-index";
        fs::create_directories(index);
        const fs::path mirror = index / (album.filename().string() + ".json");
        const fs::path visible = album / "album.json";
        AlbumLock lock(index / (album.filename().string() + ".lock"));
        NSDictionary* previous = current_index(visible, mirror);
        if (!previous && (fs::exists(visible) || fs::exists(mirror))) {
            // Preserve unreadable metadata before rebuilding it from this capture.
            for (const auto& path : {visible, mirror}) {
                if (fs::exists(path)) fs::copy_file(path, index / (std::string(NSUUID.UUID.UUIDString.UTF8String) + ".damaged.json"));
            }
        }
        NSMutableDictionary* tracks = [NSMutableDictionary dictionaryWithDictionary:previous[@"tracks"] ? previous[@"tracks"] : @{}];
        NSString* key = ns(m.id);
        if (!key.length) key = [NSString stringWithFormat:@"local:%@/%@/%d/%d/%@",ns(m.album),ns(m.artist),m.disc_number,m.track_number,ns(m.title)];
        NSDictionary* details = parse([ns(m.album_details_json) dataUsingEncoding:NSUTF8StringEncoding]);
        for (NSDictionary* row in details[@"libraryTracks"]) merge_track(tracks, row[@"persistentID"], row);
        NSMutableDictionary* current = [@{@"name":ns(m.title), @"album":ns(m.album), @"duration":@(m.duration_seconds)} mutableCopy];
        for (const auto& [label,value] : std::map<std::string,std::string>{
                {"artist",m.artist},{"albumArtist",m.album_artist},{"composer",m.composer},
                {"genre",m.genre},{"lyrics",m.lyrics},{"persistentID",m.id}}) {
            if (!value.empty()) current[ns(label)] = ns(value);
        }
        for (const auto& [label,value] : std::map<std::string,int>{{"year",m.year},{"discNumber",m.disc_number},
                {"discCount",m.disc_count},{"trackNumber",m.track_number},{"trackCount",m.track_count},{"bpm",m.bpm}}) {
            if (value > 0) current[ns(label)] = @(value);
        }
        if ([details[@"current"] isKindOfClass:NSDictionary.class]) [current addEntriesFromDictionary:details[@"current"]];
        merge_track(tracks, key, current);
        NSDictionary* catalog = parse([ns(m.catalog_details_json) dataUsingEncoding:NSUTF8StringEncoding]);
        if (catalog) tracks[key][@"catalog"] = catalog;
        NSMutableArray* takes = [NSMutableArray array];
        if (tracks[key][@"takes"]) [takes addObjectsFromArray:tracks[key][@"takes"]];
        NSDictionary* take = @{@"mode":config.mode == RecordingMode::midi_only ? @"m" : @"r",
                               @"artworkExpected":@(artwork_expected || [current[@"artworkCount"] integerValue] > 0), @"files":files};
        if (![takes containsObject:take]) [takes addObject:take];
        tracks[key][@"takes"] = takes;
        NSMutableDictionary* summary = [NSMutableDictionary dictionary];
        for (NSString* field in @[@"albumArtist",@"artist",@"composer",@"genre",@"year",@"releaseDate",@"discCount",
                                 @"trackCount",@"compilation",@"sortAlbum",@"sortAlbumArtist",@"albumRating",@"albumRatingKind",@"albumFavorited",@"albumDisliked"]) {
            NSMutableOrderedSet* values = [NSMutableOrderedSet orderedSet];
            for (NSString* trackID in [tracks.allKeys sortedArrayUsingSelector:@selector(compare:)]) {
                id value = tracks[trackID][@"metadata"][field];
                if (value) [values addObject:value];
            }
            if (values.count) summary[field] = values.array;
        }
        NSMutableDictionary* record = [@{@"schema":@1, @"album":ns(m.album), @"folder":ns(album.filename().string()),
                                          @"metadata":summary, @"tracks":tracks} mutableCopy];
        NSString* store = [previous[@"catalogAlbumID"] isKindOfClass:NSString.class]
            ? previous[@"catalogAlbumID"] : collection_id(catalog);
        NSString* artist = [previous[@"folderAlbumArtist"] isKindOfClass:NSString.class]
            ? previous[@"folderAlbumArtist"] : ns(m.album_artist);
        if (store.length) record[@"catalogAlbumID"] = store;
        if (artist.length) record[@"folderAlbumArtist"] = artist;
        NSData* doc = json_data(record);
        write_atomic(mirror, doc);
        write_atomic(visible, doc);
    }
}
}
