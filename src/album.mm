#include "album.hpp"

#import <Foundation/Foundation.h>
#include <CommonCrypto/CommonDigest.h>
#include <array>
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

NSDictionary* current_index(const fs::path& visible, const fs::path& mirror) {
    NSDictionary* current = load_index(visible);
    NSDictionary* backup = load_index(mirror);
    if (!current) return backup;
    if (!backup || [current isEqual:backup] || ![current[@"album"] isEqual:backup[@"album"]]) return current;
    NSMutableDictionary* merged = [current mutableCopy];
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
}

std::string metadata_query(const Metadata& metadata) {
    @autoreleasepool {
        NSData* data = json_data(@{@"id": ns(metadata.id), @"title": ns(metadata.title), @"album": ns(metadata.album),
                                     @"path": ns(metadata.source_path), @"seconds": @(metadata.duration_seconds),
                                     @"disc": @(metadata.disc_number), @"track": @(metadata.track_number)});
        return std::string(static_cast<const char*>(data.bytes), data.length);
    }
}

void save_album(const Config& config, const fs::path& album, const Metadata& m,
                const Artifacts& artifacts, bool artwork_expected) {
    @autoreleasepool {
        // Fingerprint the finished files, then serialize only the index merge under the lock.
        NSMutableDictionary* files = [NSMutableDictionary dictionary];
        for (const auto& [role, path] : artifacts) {
            const auto relative = path.lexically_relative(album);
            if (relative.empty() || *relative.begin() == "..") throw std::runtime_error("artifact outside its album");
            files[ns(role)] = @{@"path": ns(relative.generic_string()), @"size": @(fs::file_size(path)),
                                @"sha256": ns(digest_file(path))};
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
        [takes addObject:@{@"mode":config.mode == RecordingMode::midi_only ? @"m" : @"r",
                           @"artworkExpected":@(artwork_expected || [current[@"artworkCount"] integerValue] > 0), @"files":files}];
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
        NSData* doc = json_data(@{@"schema":@1, @"album":ns(m.album), @"folder":ns(album.filename().string()), @"metadata":summary, @"tracks":tracks});
        write_atomic(mirror, doc);
        write_atomic(visible, doc);
    }
}
}
