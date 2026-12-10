// Run the production JXA bridge against Music and Accessibility fixtures, without sending Apple events.
ObjC.import("Foundation");

function run(argv) {
    const code = ObjC.unwrap($.NSString.stringWithContentsOfFileEncodingError(argv[0], $.NSUTF8StringEncoding, null));
    const bridge = Function("Application", "delay", "$", "Date", code + "\nreturn run;");
    const id = "0123456789ABCDEF", pid = "FEDCBA9876543210", token = "a".repeat(32);
    const command = "移除下载", title = "你要保留此歌曲的原始副本吗？";
    const original = ["保留文件", "删除文件", "取消"];

    function check(label, options, expectedClicks, expectError) {
        const path = options.path || "/test/music.movpkg", clicks = [];
        let requested = false, polls = 0, enableChecks = 0, activations = 0;
        let selectionReads = 0, menuOpened = false;
        const track = {class: () => "fileTrack", persistentID: () => id, location: () => path,
            cloudStatus: () => options.cloud || "subscription"};
        const otherTrack = {persistentID: () => "AAAAAAAAAAAAAAAA"};
        const buffer = {description: () => "MusicCat " + token, persistentID: () => pid,
            tracks: {whose: () => () => [track]}};
        const music = {libraryPlaylists: [{}], userPlaylists: {whose: () => () => [buffer]},
            playlists: {whose: () => () => [buffer]},
            activate() { ++activations; }, reveal() {}, browserWindows: [{view: {persistentID: () => options.view || pid}}],
            selection() {
                if (menuOpened) throw Error("Music selection query while Song menu is tracking");
                if (++selectionReads <= (options.delayedSelection || 0)) return [];
                if (requested && options.selectionChanged)
                    return [otherTrack];
                return [track];
            }};
        const button = name => ({name: () => name, enabled: () => name !== options.disabled &&
            (name !== command || ++enableChecks > (options.enableAfter || 0)),
            click: () => { clicks.push(name); if (name === command) { requested = true; menuOpened = false; } }});
        const alert = {subrole: () => "AXDialog", staticTexts: {value: () => [options.title || title]},
            buttons: () => (options.buttons || original).map(button)};
        function windows() {
            const shown = options.existing || (requested && !options.noDialog && ++polls >= (options.delay || 1));
            const main = {subrole: () => "AXStandardWindow", sheets: () => shown && options.sheet ? [alert] : []};
            return shown && !options.sheet ? [alert, main] : [main];
        }
        Object.defineProperty(windows, "length", {value: 1});
        const menu = {name: () => "歌曲", click() { menuOpened = true; }, selected: () => menuOpened, menus: [{
            menuItems() {
                if (options.changedWhileMenuOpen) menuOpened = false;
                return [button("从资料库删除"), button(command)];
            }}]};
        const app = {frontmost: () => true, windows, menuBars: [{menuBarItems: () => [menu]}]};
        const events = {applicationProcesses: {byName: () => app}, keyCode() { menuOpened = false; }};
        const files = {NSFileManager: {defaultManager: {fileExistsAtPath: () => !options.noDialog}}};
        const invoke = bridge(name => name === "Music" ? music : events, () => {}, files);
        let error;
        try { invoke(["evict", JSON.stringify({id, pid, token, path, sourceOnly: options.sourceOnly,
            source: pid, order: options.order || [id]})]); }
        catch (cause) { error = cause; }
        if (JSON.stringify(clicks) !== JSON.stringify(expectedClicks) || Boolean(error) !== expectError ||
            (options.beforeCommand !== undefined && String(error).includes("MCAT_CLEANUP_FOCUS:") !== options.beforeCommand) ||
            (options.existing && (activations || !String(error).includes("MCAT_CLEANUP_DIALOG:"))))
            throw Error(label + " clicks=" + JSON.stringify(clicks) + " error=" + error);
    }
    check("subscription file dialog", {delay: 3}, [command, "删除文件"], false);
    check("source playlist download", {sourceOnly: true, delay: 3}, [command, "删除文件"], false);
    check("selection settles after reveal", {sourceOnly: true, delayedSelection: 2, noDialog: true}, [command], false);
    check("selection remains unavailable", {sourceOnly: true, delayedSelection: 100, beforeCommand: true}, [], true);
    check("selection changes while Song menu is open", {sourceOnly: true, changedWhileMenuOpen: true, beforeCommand: true}, [], true);
    check("different source selection", {sourceOnly: true, view: "AAAAAAAAAAAAAAAA"}, [], true);
    check("track outside local buffer", {sourceOnly: true, order: []}, [], true);
    check("download sheet", {sheet: true, buttons: [command, "取消"]}, [command, command], false);
    check("selection menu enables on a later attempt", {enableAfter: 5, noDialog: true}, [command], false);
    check("no confirmation", {noDialog: true}, [command], false);
    check("pre-existing confirmation", {existing: true}, [], true);
    check("unavailable menu action", {disabled: command}, [], true);
    check("selection changed", {selectionChanged: true, beforeCommand: false}, [command], true);
    check("imported original", {cloud: "uploaded"}, [command], true);
    check("unprotected file", {path: "/test/piano.aiff"}, [command], true);
    check("library deletion", {title: "从资料库删除？", buttons: ["取消", "删除文件"]}, [command], true);
    check("unrelated dialog with same buttons", {title: "删除所选文件？"}, [command], true);
    check("unexpected extra action", {buttons: [...original, "从资料库删除"]}, [command], true);
    check("disabled confirmation", {disabled: "删除文件"}, [command], true);

    const playbackNotice = ["複数のデバイスで音楽を再生しようとしています。",
        "ファミリープランでは、最大6人まで同時に音楽をストリーミングできます。"];
    function checkCleanupNotice(text, names, count, enabled, frontmost, expectedClicks) {
        const clicks = [];
        const dialog = {subrole: () => "AXDialog", staticTexts: {value: () => text},
            buttons: () => names.map(name => ({name: () => name, enabled: () => enabled, click: () => clicks.push(name)}))};
        const app = {windows: () => Array(count).fill(dialog), frontmost: () => frontmost};
        const invoke = bridge(name => name === "Music" ? {libraryPlaylists: [{}]} :
            {applicationProcesses: {byName: () => app}}, () => {}, {});
        const state = JSON.parse(invoke(["cleanupDialog", "{}"]));
        if (state !== (count ? "waiting" : "clear") || JSON.stringify(clicks) !== JSON.stringify(expectedClicks))
            throw Error("cleanup dialog: " + JSON.stringify([state, clicks]));
    }
    checkCleanupNotice(playbackNotice, ["OK"], 0, true, true, []);
    checkCleanupNotice(playbackNotice, ["好"], 1, true, true, ["好"]);
    checkCleanupNotice(playbackNotice, ["OK", "Continue"], 1, true, true, []);
    checkCleanupNotice(["Different notice"], ["OK"], 1, true, true, []);
    checkCleanupNotice(playbackNotice, ["OK"], 2, true, true, []);
    checkCleanupNotice(playbackNotice, ["OK"], 1, false, true, []);
    checkCleanupNotice(playbackNotice, ["OK"], 1, true, false, []);

    function checkStalled(options, expectedClick, expectedRelease) {
        const name = "Minuet", album = "Piano Works", artist = "Pianist", label = [name, album, artist].join("/");
        let open = Boolean(options.open), clicked = 0, uncertain = 0, wrong = 0;
        const track = {name: () => name, artist: () => artist, album: () => album, persistentID: () => id,
            properties: () => ({persistentID: id, name, album, class: options.local && clicked ? "fileTrack" : "sharedTrack"}),
            location: () => { if (options.local && clicked) return "/download.m4p"; throw Error("remote"); }};
        const list = {tracks: {whose: () => () => [track]}};
        const library = {tracks: {whose: () => () => options.ambiguous ? [{...track, persistentID: () => pid}] : []}};
        const music = {libraryPlaylists: [library], playerState: () => options.playing ? "playing" : "stopped",
            playlists: {whose: () => () => [list]}};
        const text = v => ({role: () => "AXStaticText", value: () => v});
        function row(owned) {
            const contents = () => [
                text(owned && !options.other ? label : "Different/Release/Artist"),
                text(owned && options.progress ? "23%" : owned && options.waiting ? "正在等待" : ""),
                {role: () => "AXButton", enabled: () => true,
                 description: () => owned && clicked && !options.unchanged ? "继续" : "取消",
                 click: () => { if (owned) ++clicked; else ++wrong; }}];
            return {uiElements: [{uiElements: contents}]};
        }
        const rows = [row(false), row(true)];
        rows.uiElements = [{staticTexts: {value: () => {
            if (clicked && options.stale && !uncertain++) { const e = Error("stale"); e.errorNumber = -1728; throw e; }
            const values = rows.map(r => r.uiElements[0].uiElements().filter(c => c.role() === "AXStaticText").map(c => c.value()));
            if (clicked && options.removed) values.pop();
            if (clicked && options.hidden) values[1] = [];
            return values;
        }}}];
        const win = {name: () => "活动", subrole: () => "AXStandardWindow", sheets: () => [],
            scrollAreas: [{tables: () => clicked && options.missingTable ? [] : [{rows}]}],
            buttons: () => [{name: () => options.paused ? "继续下载" : "暂停下载", subrole: () => null},
                {name: () => null, subrole: () => "AXCloseButton", click: () => { open = false; }}]};
        const app = {windows: () => open ? [win] : [], menuBars: [{menuBarItems: () => [{name: () => "窗口",
            menus: [{menuItems: () => [{name: () => "活动", enabled: () => true, click: () => { open = true; }}]}]}]}]};
        const invoke = bridge(n => n === "Music" ? music : {applicationProcesses: {byName: () => app}}, () => {}, {});
        const result = JSON.parse(invoke(["cancelStalledDownload", JSON.stringify({source: pid, id})]));
        if (clicked !== expectedClick || wrong || Boolean(result && result.cancelled === id) !== expectedRelease ||
            open !== Boolean(options.open)) throw Error("stalled download " + JSON.stringify([options, clicked, result]));
    }
    checkStalled({}, 1, true);
    checkStalled({stale: true}, 1, true);
    checkStalled({progress: true}, 0, false);
    checkStalled({other: true}, 0, false);
    checkStalled({ambiguous: true}, 0, false);
    checkStalled({playing: true}, 0, false);
    checkStalled({open: true}, 1, true);
    checkStalled({open: true, paused: true}, 0, false);
    checkStalled({open: true, waiting: true}, 0, false);
    checkStalled({open: true, removed: true}, 1, true);
    checkStalled({open: true, hidden: true}, 1, false);
    checkStalled({unchanged: true}, 1, false);
    checkStalled({local: true}, 1, false);
    checkStalled({missingTable: true}, 1, false);

    function checkQualityFocus(existing, request = {}) {
        let front = false, open = existing, activations = 0, closes = 0, shortcuts = 0;
        const group = {
            checkboxes: () => [{attributes: {byName: () => ({value: () => "Enable Lossless Audio Checkbox"})},
                value: () => { front = false; return 1; }}],
            uiElements: () => [{role: () => "AXStaticText", value: () => "下载："},
                {role: () => "AXPopUpButton", value: () => "AAC"}],
            buttons: () => [{name: () => "取消", enabled: () => true, click: () => {
                if (!front) throw Error("clicked in background");
                open = false; ++closes;
            }}]
        };
        const settings = {name: () => "播放", subrole: () => "AXDialog", groups: [group], sheets: [],
            toolbars: [{buttons: {name: () => ["通用", "播放"]}}]};
        const app = {windows: () => open ? [settings] : [], frontmost: () => front};
        const music = {libraryPlaylists: [{}], activate: () => { ++activations; front = true; }};
        const events = {applicationProcesses: {byName: () => app}, keystroke: () => {
            if (!front) throw Error("shortcut sent to background");
            open = true; ++shortcuts;
        }};
        const invoke = bridge(name => name === "Music" ? music : events, () => {}, {}, Date);
        let result, error;
        try { result = JSON.parse(invoke(["downloadQuality", JSON.stringify(request)])); }
        catch (cause) { error = cause; }
        if (existing) {
            if (!String(error).includes("MCAT_SETTINGS_BUSY:") || !open || activations || closes || shortcuts)
                throw Error("pre-existing settings were disturbed");
        } else if (error || !result.enabled || result.tier !== "aac" || open || closes !== 1 ||
                   shortcuts !== 1 || activations !== 2) {
            throw Error("failed to recover Music focus: " + error);
        }
    }
    checkQualityFocus(false);
    checkQualityFocus(true);
    checkQualityFocus(false, {restore: true, expected: {enabled: true, tier: "lossless"}, target: {enabled: true, tier: "hi-res"}});

    function checkVolumeNotice(lines, labels, expected, enabled = true) {
        let clicks = 0;
        const dialog = {subrole: () => "AXDialog", staticTexts: {value: () => lines},
            buttons: () => labels.map(name => ({name: () => name, enabled: () => enabled, click: () => ++clicks}))};
        const events = {applicationProcesses: {byName: () => ({windows: () => [dialog]})}};
        const invoke = bridge(name => name === "Music" ? {libraryPlaylists: [{}]} : events, () => {}, {}, Date);
        if (JSON.parse(invoke(["dismissVolumeNotice", "{}"])) !== expected || clicks !== Number(expected))
            throw Error("unexpected minimum-volume notice handling: " + lines.join(" "));
    }
    const volumeNotice = ["“音乐”音量目前已调到最低。", "若要更改音量，请拖移“音乐”窗口底部滑块。"];
    checkVolumeNotice(volumeNotice, ["好"], true);
    checkVolumeNotice(["“ミュージック”の音量が最小になっています。", "音量を変更するには、ミュージックウインドウの一番下にあるつまみをドラッグします。"], ["OK"], true);
    checkVolumeNotice(volumeNotice, ["好"], false, false);
    checkVolumeNotice(volumeNotice, ["好", "取消"], false);
    checkVolumeNotice([volumeNotice[0], "确定要退出吗？"], ["好"], false);
    checkVolumeNotice(["发生了未知错误 (7518)。"], ["好"], false);

    function checkSharePlay(label, options, expected) {
        const clicks = [], buttons = options.buttons || ["同播共享", "仅为本人开始", "取消"];
        const dialog = {subrole: () => "AXDialog", staticTexts: {value: () => [options.title || "同播共享“音乐”内容？"]},
            buttons: () => buttons.map(name => ({name: () => name, enabled: () => !options.disabled,
                click: () => clicks.push(name)}))};
        const windows = Array(options.windows ?? 1).fill(dialog);
        const center = {exists: () => true, windows: () => options.inMusic ? [] : windows};
        const buffer = {persistentID: () => pid, description: () => "MusicCat " + token,
            tracks: {whose: () => () => options.missing ? [] : [{}]}};
        const music = {libraryPlaylists: [{}], userPlaylists: {whose: () => () => [buffer]},
            soundVolume: () => 65, mute: () => false,
            playerState: () => options.playing ? "playing" : "stopped", play: () => clicks.push("play")};
        const events = {applicationProcesses: {byName: name => {
            if (name === "Music") return {windows: () => options.inMusic ? windows : []};
            if (name !== "UserNotificationCenter" || options.unavailable) throw Error("no access");
            return center;
        }}};
        const invoke = bridge(name => name === "Music" ? music : events, () => {}, {}, Date);
        let result;
        try { result = JSON.parse(invoke([options.action || "playbackPrompt", JSON.stringify({token, pid, id, cancel: options.cancel})])); }
        catch (error) { result = "error"; }
        if (JSON.stringify([result, clicks]) !== JSON.stringify(expected))
            throw Error(label + ": " + JSON.stringify([result, clicks]));
    }
    checkSharePlay("new Music prompt", {}, ["private", ["仅为本人开始"]]);
    checkSharePlay("interrupted Music start", {cancel: true}, ["cancelled", ["取消"]]);
    const imported = {inMusic: true, title: "从Apple Music曲库选择音乐以在“音乐”App中使用同播共享进行聆听。",
        buttons: ["取消", "仅为本人播放"]};
    checkSharePlay("imported music", imported, ["private", ["仅为本人播放"]]);
    checkSharePlay("interrupted imported music", {...imported, cancel: true}, ["cancelled", ["取消"]]);
    checkSharePlay("unrelated Music dialog", {...imported, title: "不支持"}, ["waiting", []]);
    checkSharePlay("English Music prompt", {title: "SharePlay “Music” content?",
        buttons: ["Cancel", "SharePlay", "Start Only for Me"]}, ["private", ["Start Only for Me"]]);
    checkSharePlay("another app", {title: "同播共享“播客”内容？"}, ["waiting", []]);
    checkSharePlay("two Music prompts", {windows: 2}, ["error", []]);
    checkSharePlay("changed choices", {buttons: ["同播共享", "取消"]}, ["error", []]);
    checkSharePlay("unavailable private option", {disabled: true}, ["waiting", []]);
    checkSharePlay("track left the buffer", {missing: true}, ["error", []]);
    checkSharePlay("another track is playing", {playing: true}, ["playing", []]);
    checkSharePlay("preexisting Music prompt", {action: "preparePlayback"}, ["error", []]);
    checkSharePlay("prepare an ordinary start", {action: "preparePlayback", windows: 0}, [{watchSharePlay: true, volume: {level: 65, muted: false}}, []]);
    checkSharePlay("prepare without Accessibility", {action: "preparePlayback", unavailable: true},
        [{watchSharePlay: false, volume: {level: 65, muted: false}}, []]);
    checkSharePlay("send the play event", {action: "play", windows: 0}, [true, ["play"]]);

    function checkBoundary(label, options, expectedStops) {
        const next = "ABCDEF0123456789";
        let time = 0, stops = 0;
        const track = {persistentID: () => options.currentID || next, class: () => time < (options.classReady || 0) ? "sharedTrack" : "urlTrack"};
        const buffer = {description: () => "MusicCat " + token, persistentID: () => pid,
            tracks: {whose: () => () => [track]}};
        const music = {libraryPlaylists: [{}], userPlaylists: {whose: () => () => [buffer]},
            playlists: {whose: () => () => [buffer]},
            playerState: () => stops || time < (options.startsAt || 0) ? "stopped" : "playing",
            currentPlaylist: {persistentID: () => options.list || null}, currentTrack: () => {
                if (time < (options.missingUntil || 0)) throw Object.assign(Error("missing track"), {errorNumber: -1728});
                return track;
            },
            playerPosition: () => options.position || 0.2, stop: () => { ++stops; }};
        const invoke = bridge(() => music, seconds => { time += seconds * 1000; }, {}, {now: () => time});
        invoke(["stop", JSON.stringify({token, pid, id, naturalEnd: true, ...options})]);
        if (stops !== expectedStops) throw Error(label + ": unexpected stop count " + stops);
    }
    checkBoundary("known recommendation at the boundary", {successor: "ABCDEF0123456789"}, 1);
    checkBoundary("Music reports stopped before switching", {startsAt: 450}, 1);
    checkBoundary("Music briefly has no current track", {missingUntil: 450}, 1);
    checkBoundary("late recommendation", {startsAt: 3250}, 1);
    checkBoundary("temporary class during transition", {classReady: 450}, 1);
    checkBoundary("known successor delayed by Apple events", {successor: "ABCDEF0123456789", position: 6}, 1);
    checkBoundary("native AutoPlay starts mid-song", {successor: "ABCDEF0123456789", position: 27}, 1);
    checkBoundary("observed stop followed by a mid-song recommendation", {startsAt: 300, position: 20}, 1);
    checkBoundary("worker saw the stop before a mid-song recommendation", {observedStop: true, position: 15}, 1);
    checkBoundary("requested track reset at its natural end before a recommendation", {observedRestart: true, position: 15}, 1);
    checkBoundary("other playlist", {list: "AAAAAAAAAAAAAAAA"}, 0);
    checkBoundary("different observed successor", {successor: "AAAAAAAAAAAAAAAA"}, 0);
    checkBoundary("already active playback", {position: 20}, 0);
    checkBoundary("interrupted capture", {naturalEnd: false}, 0);
    const sourceBatch = {sourceOnly: true, source: pid, order: [id], list: pid, naturalEnd: false};
    checkBoundary("exact track in source", {...sourceBatch, currentID: id}, 1);
    checkBoundary("another track in the same source", sourceBatch, 0);
    checkBoundary("resume with saved playback ID", {...sourceBatch, id: null, playbackID: id, currentID: id}, 1);
    checkBoundary("idle local buffer has no playback to stop", {...sourceBatch, id: null, currentID: id}, 0);
    function checkSourcePlayback(removed) {
        const first = {}, duplicate = {}, libraryTrack = {}, played = [];
        const list = {tracks: {whose: () => () => removed ? [] : [first, duplicate]}};
        const library = {tracks: {whose: () => () => [libraryTrack]}};
        const music = {libraryPlaylists: [library], playlists: {whose: () => () => [list]},
            playerState: () => "stopped", play: (t, options) => played.push([t, options.once])};
        const invoke = bridge(() => music, () => {}, {}, Date);
        const args = JSON.stringify({...sourceBatch, id, pid, token});
        invoke(["play", args]);
        if (played.length !== 1 || played[0][0] !== (removed ? libraryTrack : first) || !played[0][1])
            throw Error("wrong source track or playback mode");
        let rejected = false;
        try { invoke(["delete", args]); } catch (error) { rejected = String(error).includes("not a MusicCat playlist"); }
        if (!rejected) throw Error("source playlist deletion was not rejected");
    }
    checkSourcePlayback(false);
    checkSourcePlayback(true);
    function checkAutoPlay(label, options) {
        let open = options.open, enabled = true, changes = 0;
        const box = key => ({enabled: () => true, attributes: {byName: () => ({value: () => key})},
            value: () => Number(enabled), click: () => {
                if (key !== "autoplay") throw Error("unrelated setting changed");
                enabled = !enabled;
                ++changes;
            }});
        const win = {subrole: () => options.dialog ? "AXDialog" : "AXStandardWindow", sheets: () => [],
            splitterGroups: () => [{groups: () => [{checkboxes: () => open
                ? (options.missing ? [box("mixing")] : [box("mixing"), box("autoplay")]) : []}]}]};
        const items = {name: () => [open ? "隐藏待播清单" : "显示待播清单"],
            byName: () => ({enabled: () => true, click: () => { open = !open; }})};
        const app = {windows: () => [win], menuBars: [{menuBarItems: () => [
            {name: () => "显示", menus: [{menuItems: items}], click: () => {}}]}]};
        const invoke = bridge(name => name === "Music" ? {libraryPlaylists: [{}], activate: () => {}}
            : {applicationProcesses: {byName: () => app}}, () => {}, {}, Date);
        const value = JSON.parse(invoke(["autoplay", JSON.stringify({expected: true, target: false})]));
        if (open !== options.open || value !== options.value || changes !== options.changes) throw Error(label);
    }
    checkAutoPlay("visible AutoPlay switch", {open: true, value: false, changes: 1});
    checkAutoPlay("restore a closed queue panel", {open: false, value: false, changes: 1});
    checkAutoPlay("leave the adjacent mixing switch alone", {open: false, missing: true, value: null, changes: 0});
    checkAutoPlay("preserve an existing dialog", {open: true, dialog: true, value: null, changes: 0});
    const song = "The Well-Tempered Clavier, Book 1: Prelude and Fugue No. 2 in C Minor, BWV 847";
    const release = "Bach: The Well-Tempered Clavier, Books 1 & 2", pianist = "タチアーナ・ニコラーエワ";
    function checkPrefetchError(label, display, expected, local = false) {
        let clicks = 0;
        const track = {name: () => song, album: () => release, artist: () => pianist,
            properties: () => ({persistentID: id, name: song, album: release, class: local ? "fileTrack" : "sharedTrack"}),
            location: () => { if (local) return "/test/download.m4p"; throw Error("remote"); }};
        const list = {tracks: {whose: () => () => [track]}};
        const music = {libraryPlaylists: [list], playlists: {whose: () => () => [list]}};
        const message = "下载“" + display + "”时发生了问题。发生未知错误(7518)。";
        const ok = {name: () => "好", enabled: () => true, click: () => { ++clicks; }};
        const modal = {subrole: () => "AXDialog", buttons: () => [ok], staticTexts: {value: () => [message]}};
        const app = {windows: () => [modal], frontmost: () => true};
        const se = {applicationProcesses: {byName: () => app}};
        const invoke = bridge(name => name === "Music" ? music : se, () => {}, {}, Date);
        const result = JSON.parse(invoke(["downloadFailure", JSON.stringify({source:pid, ids:[id]})]));
        if (expected ? (!result || result.id !== id || clicks !== 1) : (result !== null || clicks !== 0))
            throw Error(label + ": " + JSON.stringify([result, clicks]));
    }
    checkPrefetchError("title in a download error", song, true);
    checkPrefetchError("Music 7518 with title, album and artist", [song, release, pianist].join("/"), true);
    checkPrefetchError("another performance with the same title", [song, release, "Other pianist"].join("/"), false);
    checkPrefetchError("a late error after the download completed", [song, release, pianist].join("/"), false, true);
    checkPrefetchError("unidentified 7518", "", false);
    return "Download confirmation, private playback and track boundary checks passed";
}
