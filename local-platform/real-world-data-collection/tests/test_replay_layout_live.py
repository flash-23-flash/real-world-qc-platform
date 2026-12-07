"""Read-only browser validation of the real replay UI (no review/save clicks).

By default the four edited UI assets are routed from this checkout while real
recordings remain on the production read-only API. Pass --live after deployment
to exercise only the deployed assets. Mutating HTTP requests are blocked.
"""

import argparse
import hashlib
import json
import math
import re
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, sync_playwright


ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "replay_static"
URL = "http://qc.example.invalid:43194/?session=-_20261004_145413_8145fda8"
ASSETS = {"/timeline.html", "/timeline.css", "/timeline.js", "/qc_platform.js"}


def inspect(page):
    return page.evaluate("""() => {
      const grid = document.querySelector('#cameras');
      const cameraPanel = document.querySelector('.cameras-panel');
      const dock = document.querySelector('.timeline-dock');
      const cards = [...grid.querySelectorAll('.camera-card')];
      const cells = [...grid.children].filter(el=>el.matches('.camera-card,.trajectory-panel'));
      const trajectory = document.querySelector('.trajectory-panel');
      const rect = element => {
        const r = element.getBoundingClientRect();
        return {x:r.x,y:r.y,width:r.width,height:r.height,bottom:r.bottom};
      };
      const gridStyle = getComputedStyle(grid);
      const rows = [...new Set(cells.map(card => Math.round(card.getBoundingClientRect().top)))];
      const positions=cells.map(el=>({
        type:el.matches('.trajectory-panel')?'trajectory':'camera',
        topic:el.querySelector('.camera-name')?.textContent,
        gripperPosition:el.dataset.gripperPosition || null,
        ...rect(el)
      }));
      const images = cards.map(card => {
        const image = card.querySelector('img');
        const visual = card.querySelector('.camera-visual');
        return {topic:card.querySelector('.camera-name')?.textContent,
          loaded:!!image?.naturalWidth, naturalWidth:image?.naturalWidth,
          naturalHeight:image?.naturalHeight, visual:visual ? rect(visual) : null,
          image:image ? rect(image) : null};
      });
      const doc = document.documentElement;
      return {
        viewport:{width:innerWidth,height:innerHeight},
        scrollWidth:doc.scrollWidth, clientWidth:doc.clientWidth,
        cameraCount:cards.length, rowCount:rows.length, rowTops:rows,
        cellCount:cells.length, cellPositions:positions,
        trajectoryCount:document.querySelectorAll('.trajectory-panel').length,
        trajectoryCanvasCount:document.querySelectorAll('#trajectory').length,
        trajectoryInGrid:trajectory?.parentElement===grid,
        trajectoryLastCell:cells.at(-1)===trajectory,
        columns:gridStyle.gridTemplateColumns, gap:gridStyle.gap,
        dockPosition:getComputedStyle(dock).position,
        dockImmediatelyAfterCameras:cameraPanel.nextElementSibling===dock,
        dockGap:Math.round((dock.getBoundingClientRect().top-cameraPanel.getBoundingClientRect().bottom)*100)/100,
        cameraPanel:rect(cameraPanel), dock:rect(dock), images,
        pauseSummary:document.querySelector('#pause-summary')?.textContent,
        pauseMarkers:[...document.querySelectorAll('#pause-markers button')].map(b=>({title:b.title,left:b.style.left,width:b.style.width})),
        sessionId:document.querySelector('#session-id')?.textContent,
        snapshotState:document.querySelector('#snapshot-state')?.textContent,
        overflows:[...document.querySelectorAll('body *')].filter(el=>{
          const r=el.getBoundingClientRect(); return r.width>0 && r.right>innerWidth+1;
        }).slice(0,12).map(el=>({tag:el.tagName,id:el.id,class:el.className,right:el.getBoundingClientRect().right}))
      };
    }""")


def canvas_digest(page):
    data = page.locator("#trajectory").evaluate("canvas=>canvas.toDataURL()")
    return hashlib.sha256(data.encode()).hexdigest()


def exercise_map(page, trajectory_data):
    canvas = page.locator("#trajectory")
    page.locator("#fit-map").click()
    before = canvas_digest(page)
    canvas.hover()
    page.mouse.wheel(0, -160)
    page.wait_for_timeout(200)
    zoomed = canvas_digest(page)
    box = canvas.bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] / 2 + 28, box["y"] + box["height"] / 2 + 18, steps=4)
    page.mouse.up()
    dragged = canvas_digest(page)
    page.locator("#fit-map").click()
    fitted = canvas_digest(page)
    result = {"zoomChangesCanvas":before != zoomed,"dragChangesCanvas":zoomed != dragged,"fitRestoresCanvas":fitted == before}
    groups = trajectory_data[-1].get("groups", []) if trajectory_data else []
    points = [p for p in (groups[0].get("points", []) if groups else []) if all(isinstance(p.get(k), (int, float)) and math.isfinite(p[k]) for k in ("t", "x", "y"))]
    if points:
        points.sort(key=lambda p:p["t"])
        x0, x1 = min(p["x"] for p in points), max(p["x"] for p in points)
        y0, y1 = min(p["y"] for p in points), max(p["y"] for p in points)
        box = canvas.bounding_box()
        scale = max(.01, min((box["width"]-80)/max(x1-x0,1), (box["height"]-95)/max(y1-y0,1)))
        point = points[len(points)//2]
        px = box["width"]/2 + (point["x"]-(x0+x1)/2)*scale
        py = box["height"]/2 - (point["y"]-(y0+y1)/2)*scale
        old_seek = float(page.locator("#seek").input_value())
        page.mouse.click(box["x"]+px, box["y"]+py)
        new_seek = float(page.locator("#seek").input_value())
        result.update(clickChangesSeek=abs(new_seek-old_seek)>1,clickSeek=new_seek,clickReferenceTime=point["t"])
    return result


def exercise_image_selection(page):
    page.evaluate("""() => {
      window.__replayTestTrajectoryPanel=document.querySelector('.trajectory-panel');
      window.__replayTestTrajectoryCanvas=document.querySelector('#trajectory');
    }""")
    labels = page.locator("#topics .topic-row:has(.kind-dot.image) input:checked").evaluate_all("nodes=>nodes.map(n=>n.getAttribute('aria-label'))")

    def set_checked(label, checked):
        page.get_by_role("checkbox", name=label, exact=True, include_hidden=True).evaluate("(el,value)=>{el.checked=value;el.dispatchEvent(new Event('change',{bubbles:true}));}", checked)

    def identity():
        return page.evaluate("""() => ({
          samePanel:document.querySelector('.trajectory-panel')===window.__replayTestTrajectoryPanel,
          sameCanvas:document.querySelector('#trajectory')===window.__replayTestTrajectoryCanvas,
          panelCount:document.querySelectorAll('.trajectory-panel').length,
          canvasCount:document.querySelectorAll('#trajectory').length,
          inGrid:document.querySelector('.trajectory-panel')?.parentElement===document.querySelector('#cameras'),
          imageCount:document.querySelectorAll('#cameras .camera-card').length
        })""")

    if not labels:
        return {"passed":False,"error":"No selected image topics"}
    set_checked(labels[0], False)
    single_off = identity()
    set_checked(labels[0], True)
    restored_once = identity()
    for label in labels:
        set_checked(label, False)
    all_off = identity()
    for label in labels:
        set_checked(label, True)
    restored_all = identity()
    stages = {"singleOff":single_off,"restoredOnce":restored_once,"allOff":all_off,"restoredAll":restored_all}
    passed = all(s["samePanel"] and s["sameCanvas"] and s["panelCount"] == s["canvasCount"] == 1 and s["inGrid"] for s in stages.values())
    passed = passed and all_off["imageCount"] == 0 and restored_all["imageCount"] == len(labels)
    return {"passed":passed,**stages}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--url", default=URL)
    parser.add_argument("--output", type=Path, default=ROOT / "replay_ui_20261015")
    parser.add_argument("--layout-only", action="store_true", help="Validate deployed layout without repeated cold-frame/selection stress requests")
    args = parser.parse_args()
    args.output.mkdir(exist_ok=True, parents=True)
    mode = "live" if args.live else "local_assets"
    errors, failed_requests, blocked_writes, routed, trajectory_responses = [], [], [], [], []

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", headless=True)
        context = browser.new_context(viewport={"width":1920,"height":1080}, device_scale_factor=1)

        def route_request(route):
            request = route.request
            path = urlsplit(request.url).path
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                blocked_writes.append({"method":request.method,"url":request.url})
                route.abort()
            elif not args.live and path in ASSETS:
                content_type = {".html":"text/html; charset=utf-8", ".js":"text/javascript; charset=utf-8", ".css":"text/css; charset=utf-8"}[Path(path).suffix]
                routed.append(path)
                route.fulfill(body=(STATIC / path[1:]).read_bytes(), content_type=content_type)
            else:
                route.continue_()

        context.route("**/*", route_request)
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("requestfailed", lambda request: failed_requests.append({"url":request.url,"error":request.failure}))
        def observe_response(response):
            if urlsplit(response.url).path.endswith("/trajectory") and response.ok:
                trajectory_responses.append(response)
        page.on("response", observe_response)
        page.goto(args.url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector("#cameras .camera-card", timeout=60000)
        page.locator(".cameras-panel").evaluate("el=>el.scrollIntoView({block:'start'})")
        page.screenshot(path=str(args.output / f"{mode}_loading.png"))
        print("Camera cards mounted; waiting for image decoding", flush=True)
        try:
            page.wait_for_function("""() => [...document.querySelectorAll('#cameras .camera-card img')].some(img=>img.naturalWidth>0)""", timeout=60000)
        except PlaywrightTimeoutError:
            page.screenshot(path=str(args.output / f"{mode}_error.png"))
            print(json.dumps({"pageErrors":errors,"failedRequests":failed_requests,"state":inspect(page)}, ensure_ascii=False, indent=2), flush=True)
            raise
        page.wait_for_timeout(1500)
        try:
            page.wait_for_function("""() => {
              const text=document.querySelector('#pause-summary')?.textContent || '';
              return text && !text.includes('读取位姿') && !text.includes('等待位姿');
            }""", timeout=60000)
        except PlaywrightTimeoutError:
            errors.append("Pause detection still waiting for trajectory after 60 seconds")
        page.locator(".cameras-panel").evaluate("el=>el.scrollIntoView({block:'start'})")
        desktop = inspect(page)
        page.screenshot(path=str(args.output / f"{mode}_desktop.png"))
        print(f"Desktop screenshot captured: {args.output / f'{mode}_desktop.png'}", flush=True)
        page.locator(".visual-column").screenshot(path=str(args.output / f"{mode}_visual_column.png"))
        pause_click = None
        markers = page.locator("#pause-markers button")
        if markers.count():
            marker = markers.first
            label = marker.get_attribute("title")
            marker.click()
            page.wait_for_timeout(1000)
            pause_click = {"title":label,"seek":page.locator("#seek").input_value(),"time":page.locator("#current-time").text_content()}
            match = re.search(r"(\d+):(\d+\.\d+)", label or "")
            pause_click["matchesStart"] = bool(match) and abs(float(pause_click["seek"])-(int(match[1])*60+float(match[2])))<.002
        page.wait_for_function("() => document.querySelector('#snapshot-state').classList.contains('ready')", timeout=60000)
        map_interactions = {} if args.layout_only else exercise_map(page, [response.json() for response in trajectory_responses])
        selection_interactions = {"skipped":True} if args.layout_only else exercise_image_selection(page)
        if not args.layout_only:
            page.wait_for_function("() => document.querySelector('#snapshot-state').classList.contains('ready')", timeout=60000)
        page.set_viewport_size({"width":390,"height":844})
        page.wait_for_timeout(500)
        page.locator(".cameras-panel").evaluate("el=>el.scrollIntoView({block:'start'})")
        mobile = inspect(page)
        page.screenshot(path=str(args.output / f"{mode}_mobile.png"))
        context.close()
        browser.close()

    grippers = [p for p in desktop["cellPositions"] if p["gripperPosition"]]
    left = next((p for p in grippers if p["gripperPosition"] == "left"), None)
    right = next((p for p in grippers if p["gripperPosition"] == "right"), None)
    cell_left = min(p["x"] for p in desktop["cellPositions"])
    cell_right = max(p["x"] + p["width"] for p in desktop["cellPositions"])
    checks = {
        "desktop_four_columns":len(desktop["columns"].split()) == 4,
        "seven_images_plus_trajectory_eight_cells":desktop["cameraCount"] == 7 and desktop["cellCount"] == 8,
        "desktop_two_rows":desktop["rowCount"] == 2,
        "single_trajectory_panel_and_canvas":desktop["trajectoryCount"] == desktop["trajectoryCanvasCount"] == 1,
        "trajectory_inside_grid_last_cell":desktop["trajectoryInGrid"] and desktop["trajectoryLastCell"],
        "gripper_views_at_same_row_ends":bool(left and right and abs(left["y"]-right["y"])<1 and abs(left["x"]-cell_left)<1 and abs(right["x"]+right["width"]-cell_right)<1),
        "dock_inline":desktop["dockPosition"] not in {"fixed", "sticky"},
        "dock_after_cameras":desktop["dockImmediatelyAfterCameras"],
        "dock_compact_gap":0 <= desktop["dockGap"] <= 16,
        "mobile_no_horizontal_overflow":mobile["scrollWidth"] <= mobile["clientWidth"] + 1,
        "no_page_errors":not errors,
        "no_mutating_requests":not blocked_writes,
        "pause_marker_seeks_to_start":bool(pause_click and pause_click.get("matchesStart")),
    }
    if not args.layout_only:
        checks["trajectory_zoom_pan_fit_click"] = all(map_interactions.get(key,False) for key in ("zoomChangesCanvas","dragChangesCanvas","fitRestoresCanvas","clickChangesSeek"))
        checks["image_selection_preserves_original_trajectory"] = selection_interactions["passed"]
    result = {"mode":mode,"url":args.url,"checks":checks,"desktop":desktop,"mobile":mobile,"pauseClick":pause_click,"mapInteractions":map_interactions,"selectionInteractions":selection_interactions,"pageErrors":errors,"failedRequests":failed_requests,"blockedWrites":blocked_writes,"routedAssets":sorted(set(routed))}
    result_path = args.output / f"{mode}_results.json"
    result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"checks":checks,"cameraCount":desktop["cameraCount"],"pauseSummary":desktop["pauseSummary"],"errors":errors,"report":str(result_path)}, ensure_ascii=False, indent=2))
    raise SystemExit(0 if all(checks.values()) else 1)


if __name__ == "__main__":
    main()
