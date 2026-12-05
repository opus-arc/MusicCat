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
        let requested = false, polls = 0, enableChecks = 0;
        const track = {class: () => "fileTrack", persistentID: () => id, location: () => path,
            cloudStatus: () => options.cloud || "subscription"};
        const buffer = {description: () => "MusicCat " + token, persistentID: () => pid,
            tracks: {whose: () => () => [track]}};
        const music = {libraryPlaylists: [{}], userPlaylists: {whose: () => () => [buffer]},
            activate() {}, reveal() {}, browserWindows: [{view: {persistentID: () => pid}}],
            selection: () => requested && options.selectionChanged ? [] : [track]};
        const button = name => ({name: () => name, enabled: () => name !== options.disabled &&
            (name !== command || ++enableChecks > (options.enableAfter || 0)),
            click: () => { clicks.push(name); if (name === command) requested = true; }});
        const alert = {subrole: () => "AXDialog", staticTexts: {value: () => [options.title || title]},
            buttons: () => (options.buttons || original).map(button)};
        function windows() {
            const shown = options.existing || (requested && !options.noDialog && ++polls >= (options.delay || 1));
            const main = {subrole: () => "AXStandardWindow", sheets: () => shown && options.sheet ? [alert] : []};
            return shown && !options.sheet ? [alert, main] : [main];
        }
        Object.defineProperty(windows, "length", {value: 1});
        const menu = {name: () => "歌曲", click() {}, selected: () => false, menus: [{
            menuItems: () => [button("从资料库删除"), button(command)]}]};
        const app = {frontmost: () => true, windows, menuBars: [{menuBarItems: () => [menu]}]};
        const events = {applicationProcesses: {byName: () => app}, keyCode() {}};
        const files = {NSFileManager: {defaultManager: {fileExistsAtPath: () => !options.noDialog}}};
        const invoke = bridge(name => name === "Music" ? music : events, () => {}, files);
        let error;
        try { invoke(["evict", JSON.stringify({id, pid, token, path})]); }
        catch (cause) { error = cause; }
        if (JSON.stringify(clicks) !== JSON.stringify(expectedClicks) || Boolean(error) !== expectError)
            throw Error(label + " clicks=" + JSON.stringify(clicks) + " error=" + error);
    }
    check("subscription file dialog", {delay: 3}, [command, "删除文件"], false);
    check("download sheet", {sheet: true, buttons: [command, "取消"]}, [command, command], false);
    check("selection menu enables on a later attempt", {enableAfter: 5, noDialog: true}, [command], false);
    check("no confirmation", {noDialog: true}, [command], false);
    check("pre-existing confirmation", {existing: true}, [], true);
    check("unavailable menu action", {disabled: command}, [], true);
    check("selection changed", {selectionChanged: true}, [command], true);
    check("imported original", {cloud: "uploaded"}, [command], true);
    check("unprotected file", {path: "/test/piano.aiff"}, [command], true);
    check("library deletion", {title: "从资料库删除？", buttons: ["取消", "删除文件"]}, [command], true);
    check("unrelated dialog with same buttons", {title: "删除所选文件？"}, [command], true);
    check("unexpected extra action", {buttons: [...original, "从资料库删除"]}, [command], true);
    check("disabled confirmation", {disabled: "删除文件"}, [command], true);

    function checkBoundary(label, options, expectedStops) {
        const next = "ABCDEF0123456789";
        let time = 0, stops = 0;
        const track = {persistentID: () => next, class: () => time < (options.classReady || 0) ? "sharedTrack" : "urlTrack"};
        const buffer = {description: () => "MusicCat " + token, persistentID: () => pid,
            tracks: {whose: () => () => [track]}};
        const music = {libraryPlaylists: [{}], userPlaylists: {whose: () => () => [buffer]},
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
    checkBoundary("other playlist", {list: "AAAAAAAAAAAAAAAA"}, 0);
    checkBoundary("different observed successor", {successor: "AAAAAAAAAAAAAAAA"}, 0);
    checkBoundary("already active playback", {position: 20}, 0);
    checkBoundary("interrupted capture", {naturalEnd: false}, 0);
    return "Download confirmation and playback boundary checks passed";
}
