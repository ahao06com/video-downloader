  const TOKEN = "__TOOL_TOKEN__";

  const state = {
    info: null,
    selectedParts: new Set(),
    selectedImages: new Set(),
    busy: false,
    taskId: null,
    pollTimer: null,
    logOffset: 0,
    lastLogCount: 0,
    configTimer: null,
    coverDir: "",
    coverPending: false,
    requestInFlight: false,
    serviceOnline: false,
    serviceWatchStarted: false,
    sphPollTimer: null,
    sph: null
  };

  function el(id) { return document.getElementById(id); }

  function toast(message, duration) {
    const box = el("toast");
    box.textContent = message;
    box.classList.add("show");
    clearTimeout(toast._timer);
    toast._timer = setTimeout(function() { box.classList.remove("show"); }, duration || 2400);
  }

  function formatDuration(seconds) {
    let total = Math.round(Number(seconds || 0));
    if (!total || total < 0) return "";
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) return h + ":" + String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0");
    return m + ":" + String(s).padStart(2, "0");
  }

  async function api(path, options) {
    options = options || {};
    const headers = Object.assign({ "X-Tool-Token": TOKEN }, options.headers || {});
    let body = options.body;
    if (body !== undefined && typeof body !== "string" && !(body instanceof Blob)) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(body);
    }
    let response;
    try {
      response = await fetch(path, {
        method: options.method || (body !== undefined ? "POST" : "GET"),
        headers: headers,
        body: body,
        cache: "no-store"
      });
    } catch (networkError) {
      state.serviceOnline = false;
      setService(false, "本地服务已断开，请重新打开桌面快捷方式");
      throw new Error("本地服务已断开，请重新双击桌面上的「视频下载工具」快捷方式");
    }
    if (options.blob && response.ok) return response.blob();
    let data = null;
    try { data = await response.json(); } catch (e) { data = null; }
    if (response.status === 403) {
      let last = 0;
      try { last = Number(sessionStorage.getItem("toolAuthReload") || "0"); } catch (e) {}
      if (Date.now() - last > 10000) {
        try { sessionStorage.setItem("toolAuthReload", String(Date.now())); } catch (e) {}
        setTimeout(function() { window.location.reload(); }, 200);
        throw new Error("页面连接已更新，正在刷新…");
      }
    }
    if (!response.ok || (data && data.ok === false)) {
      const message = (data && data.error) || ("请求失败（HTTP " + response.status + "）");
      const error = new Error(message);
      error.status = response.status;
      error.verification = data && data.verification;
      throw error;
    }
    return data || {};
  }

  function watchService() {
    if (state.serviceWatchStarted) return;
    state.serviceWatchStarted = true;
    function tick() {
      fetch("/api/ping", { cache: "no-store" })
        .then(function(resp) { return resp.ok ? resp.json() : null; })
        .then(function(data) {
          const online = !!(data && data.app === "video-downloader");
          if (online) {
            if (!state.serviceOnline) {
              window.location.reload();
              return;
            }
            setService(true, "v" + data.version + " · 已连接");
          } else {
            state.serviceOnline = false;
            setService(false, "本地服务已断开");
          }
        })
        .catch(function() {
          if (state.serviceOnline) {
            setService(false, "本地服务已断开，请重新打开桌面快捷方式");
          }
          state.serviceOnline = false;
        })
        .finally(function() {
          setTimeout(tick, 3000);
        });
    }
    tick();
  }

  function setService(ok, text) {
    const pill = el("servicePill");
    pill.classList.toggle("ok", !!ok);
    el("serviceText").textContent = text || (ok ? "本地服务 · 已连接" : "本地服务未连接");
  }

  function showOffline(title, message) {
    el("overlayTitle").textContent = title || "本地服务未启动";
    el("overlayText").textContent = message || "请双击桌面上的「视频下载工具」快捷方式重新打开。";
    el("offlineOverlay").classList.remove("hidden");
  }

  function hideOffline() {
    el("offlineOverlay").classList.add("hidden");
  }

  function showVerification(details, message, browser) {
    el("ytHeading").textContent = details.reason === "browser" ? "请检查浏览器登录状态" : "需要 YouTube 验证";
    el("ytTitle").textContent = details.title || "";
    el("ytMessage").textContent = message;
    const validId = /^[A-Za-z0-9_-]{11}$/.test(details.video_id || "");
    el("ytWatch").href = "https://www.youtube.com/" + (validId ? "watch?v=" + details.video_id : "");
    el("ytWatch").textContent = validId ? "打开原视频 ↗" : "打开 YouTube ↗";
    el("ytBrowser").value = browser;
    el("ytCheck").classList.remove("hidden");
    el("statusLine").textContent = el("ytHeading").textContent;
  }

  function showParseError(message) {
    const box = el("parseError");
    box.textContent = message || "解析失败";
    box.classList.remove("hidden");
  }

  function setParseLoading(loading) {
    const btn = el("parseBtn");
    btn.classList.toggle("loading", !!loading);
    btn.textContent = loading ? "解析中" : "解析";
    btn.disabled = !!loading || state.busy;
    el("cookiesSelect").disabled = !!loading || state.busy;
  }

  function updateQualityHint() {
    const platform = state.info && state.info.platform ? state.info.platform : "";
    const cookies = state.info?.retryBrowser || el("cookiesSelect").value;
    const hint = el("qualityHint");
    if (state.info && state.info.media_type === "images") {
      hint.textContent = "图片作品将按原图保存，画质与音频选项不生效。";
    } else if (state.info && state.info.resolver === "douyin-video-ssr") {
      hint.textContent = "按抖音公开播放源的画质保存，可选「仅音频 MP3」。";
    } else if (platform === "快手" || platform === "视频号") {
      hint.textContent = "该平台使用平台当前提供的画质；选择「仅音频 MP3」会提取音频。";
    } else if (platform === "哔哩哔哩" && cookies === "none") {
      hint.textContent = "B站未登录最高 1080P；选择浏览器 Cookie 可尝试更高画质。";
    } else if (cookies !== "none") {
      const names = { edge: "Edge", chrome: "Chrome", firefox: "Firefox" };
      hint.textContent = "将读取 " + names[cookies] + " 的登录 Cookie，需先在浏览器登录对应平台。";
    } else {
      hint.textContent = "画质取决于平台支持的最高清晰度和链接权限。";
    }
  }

  function saveConfigSoon() {
    clearTimeout(state.configTimer);
    state.configTimer = setTimeout(function() {
      api("/api/config", {
        method: "POST",
        body: {
          save_dir: el("saveDir").value.trim(),
          quality: el("qualitySelect").value,
          cookies: el("cookiesSelect").value
        }
      }).catch(function() { toast("设置未保存，请检查本地服务及目录写入权限。"); });
    }, 350);
  }

  function selectedFormat() {
    if (!state.info || !state.info.still_frame) return "default";
    return document.querySelector("#stillOptions input:checked").value;
  }

  function updateDownloadLabel() {
    const labels = { image: "下载图片", video: "下载视频", audio: "下载音频" };
    const isImages = state.info && state.info.media_type === "images";
    el("downloadBtnLabel").textContent = labels[selectedFormat()] || (isImages ? "保存所选图片" : "开始下载");
  }

  function showStillOptions(still) {
    el("stillOptions").classList.toggle("hidden", !still);
    el("qualitySelect").closest(".field").classList.toggle("hidden", !!still);
    el("cookiesSelect").closest(".field").classList.toggle("hidden", !!still);
    el("sphLoginField").classList.toggle("hidden", !!still);
    if (still) {
      el("stillImage").checked = true;
      el("stillSize").textContent = "PNG · " + still.width + " × " + still.height;
    }
  }

  function invalidateInfo() {
    if (!el("ytCheck").classList.contains("hidden")) {
      el("ytCheck").classList.add("hidden");
      el("ytBrowser").value = "none";
      if (!state.busy) resetProgress("等待解析链接");
    }
    if (state.info) {
      state.info = null;
      showStillOptions(null);
      updateDownloadLabel();
      updateQualityHint();
      state.selectedParts = new Set();
      state.selectedImages = new Set();
      el("infoCard").classList.add("hidden");
      el("downloadBtn").disabled = true;
      if (!state.busy) resetProgress("等待解析链接");
    }
    el("parseError").classList.add("hidden");
  }

  function updatePartsCount() {
    const all = document.querySelectorAll("#partsList input[type=checkbox]");
    el("partsCount").textContent = "已选 " + state.selectedParts.size + " / " + all.length;
    if (all.length > 0) {
      el("downloadBtn").disabled = state.busy || state.selectedParts.size === 0;
    }
  }

  function setAllParts(flag) {
    document.querySelectorAll("#partsList input[type=checkbox]").forEach(function(cb) {
      cb.checked = flag;
      const index = Number(cb.value);
      if (flag) state.selectedParts.add(index);
      else state.selectedParts.delete(index);
      const item = cb.closest(".part-item");
      if (item) item.classList.toggle("checked", flag);
    });
    updatePartsCount();
  }

  function updateImageCount() {
    const all = document.querySelectorAll("#imagesList input[type=checkbox]");
    el("imagesCount").textContent = "已选 " + state.selectedImages.size + " / " + all.length;
    if (state.info && state.info.media_type === "images") {
      el("downloadBtn").disabled = state.busy || state.selectedImages.size === 0;
    }
  }

  function setAllImages(flag) {
    document.querySelectorAll("#imagesList input[type=checkbox]").forEach(function(cb) {
      cb.checked = flag;
      const number = Number(cb.value);
      if (flag) state.selectedImages.add(number);
      else state.selectedImages.delete(number);
      const box = cb.closest(".image-thumb");
      if (box) {
        box.classList.toggle("selected", flag);
        box.classList.toggle("unselected", !flag);
      }
    });
    updateImageCount();
  }

  let wallpaperURL = "";
  let wallBusy = false;

  function applyWallpaper(mode, blob) {
    if (blob) {
      if (wallpaperURL) URL.revokeObjectURL(wallpaperURL);
      wallpaperURL = URL.createObjectURL(blob);
      document.body.style.setProperty("--custom-wall", 'url("' + wallpaperURL + '")');
      el("customSample").classList.remove("empty");
      el("uploadLabel").textContent = "更换壁纸";
    }
    document.body.classList.toggle("plain", mode === "plain");
    document.body.classList.toggle("custom", mode === "custom");
    document.querySelectorAll(".wall-tile").forEach(tile => {
      tile.setAttribute("aria-pressed", String(mode === tile.dataset.mode));
    });
  }

  async function restoreWallpaper(mode, hasCustom) {
    if (!mode) {
      mode = "default";
      try { if (localStorage.getItem("plainBackdrop") === "yes") mode = "plain"; } catch {}
    }
    try {
      const blob = hasCustom ? await api("/api/wallpaper", {blob:true}) : null;
      applyWallpaper(mode === "custom" && !blob ? "default" : mode, blob);
    } catch (err) {
      applyWallpaper(mode === "custom" ? "default" : mode);
      toast("未能载入自定义壁纸，请重新上传");
    } finally {
      el("wallSwitch").disabled = false;
    }
  }

  async function prepareWallpaper(file) {
    if (!["image/jpeg", "image/png", "image/webp"].includes(file.type)) {
      throw new Error("请选择 JPG、PNG 或 WebP 图片");
    }
    if (file.size > 20 * 1024 * 1024) throw new Error("图片超过 20 MB，请换一张小些的图片");
    let image;
    try { image = await createImageBitmap(file); }
    catch { throw new Error("这张图片无法打开，请换一张图片"); }
    const canvas = document.createElement("canvas");
    try {
      const scale = Math.min(1, 3840 / Math.max(image.width, image.height));
      canvas.width = Math.max(1, Math.round(image.width * scale));
      canvas.height = Math.max(1, Math.round(image.height * scale));
      const ctx = canvas.getContext("2d");
      ctx.fillStyle = "#0e1938";
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.imageSmoothingQuality = "high";
      ctx.drawImage(image, 0, 0, canvas.width, canvas.height);
    } finally { image.close(); }
    const jpeg = await new Promise(resolve => canvas.toBlob(resolve, "image/jpeg", 0.92));
    if (!jpeg || jpeg.size > 16 * 1024 * 1024) throw new Error("处理后的壁纸过大，请换一张图片");
    return jpeg;
  }

  async function setWallpaper(mode, file) {
    if (wallBusy) return;
    if (mode === "custom" && !file && !wallpaperURL) {
      el("wallFile").click();
      return;
    }
    wallBusy = true;
    const message = el("wallMessage");
    const controls = document.querySelectorAll(".wall-tile, #wallUpload");
    controls.forEach(btn => { btn.disabled = true; });
    message.classList.remove("failed");
    message.textContent = file ? "正在处理图片…" : "正在应用…";
    try {
      const jpeg = file ? await prepareWallpaper(file) : null;
      if (jpeg) await api("/api/wallpaper", {body:jpeg});
      else await api("/api/config", {body:{wallpaper:mode}});
      applyWallpaper(mode, jpeg);
      el("wallDialog").close();
      toast(file ? "已保存并应用自定义壁纸" : "已切换背景");
    } catch (err) {
      message.classList.add("failed");
      message.textContent = err.message;
      if (!el("wallDialog").open) toast(err.message);
    } finally {
      wallBusy = false;
      controls.forEach(btn => { btn.disabled = false; });
    }
  }

  function bindWallpaper() {
    const dialog = el("wallDialog");
    el("wallSwitch").addEventListener("click", () => {
      if (!wallBusy) el("wallMessage").textContent = "";
      dialog.showModal();
    });
    el("wallClose").addEventListener("click", () => dialog.close());
    el("wallUpload").addEventListener("click", () => el("wallFile").click());
    el("wallFile").addEventListener("change", event => {
      const file = event.target.files[0];
      event.target.value = "";
      if (file) setWallpaper("custom", file);
    });
    document.querySelectorAll(".wall-tile").forEach(tile =>
      tile.addEventListener("click", () => setWallpaper(tile.dataset.mode)));
  }

  function coverDirectory() {
    return state.coverDir || el("saveDir").value.trim();
  }

  function updateCoverDir() {
    const path = el("coverDir");
    path.textContent = coverDirectory() || "视频目录";
    path.title = path.textContent;
    el("resetCoverDir").classList.toggle("hidden", !state.coverDir);
    el("pickCoverDir").disabled = el("resetCoverDir").disabled = state.coverPending;
    el("saveCover").disabled = state.coverPending || !state.info?.asset_id || !state.info.thumbnail;
  }

  function renderAssets(info) {
    const copy = el("copyCaption");
    copy.disabled = !info.caption;
    copy.title = copy.disabled ? "作品未提供文案" : "将作品文案复制到剪贴板";
    el("manualCaption").classList.add("hidden");
    el("manualCaption").value = "";
    el("captionNote").textContent = copy.disabled ? copy.title : "";
    const cover = el("saveCover");
    const available = info.asset_id && info.thumbnail;
    cover.title = available ? "将封面图片保存到下方目录" : "作品未提供封面";
    cover.classList.remove("loading");
    const note = el("coverNote");
    note.classList.remove("failed");
    note.textContent = available ? "" : cover.title;
    note.title = "";
    updateCoverDir();
  }

  async function copyCaption() {
    const info = state.info;
    const btn = el("copyCaption");
    if (!info?.caption || btn.disabled) return;
    btn.disabled = true;
    const manual = el("manualCaption");
    try {
      await navigator.clipboard.writeText(info.caption);
      if (state.info !== info) return;
      manual.classList.add("hidden");
      el("captionNote").textContent = "文案已复制";
    } catch {
      if (state.info !== info) return;
      manual.value = info.caption;
      manual.classList.remove("hidden");
      manual.focus();
      manual.select();
      el("captionNote").textContent = "浏览器未允许自动复制。已选中文案，请按 Ctrl+C 复制。";
    } finally {
      if (state.info === info) btn.disabled = false;
    }
  }

  async function chooseCoverDir(reset) {
    if (state.coverPending) return;
    state.coverPending = true;
    updateCoverDir();
    try {
      let dir = "";
      if (!reset) {
        const result = await api("/api/pick-folder", {body:{initial:coverDirectory(), kind:"cover"}});
        if (!result.path) return;
        dir = result.path;
      }
      await api("/api/config", {body:{cover_dir:dir}});
      state.coverDir = dir;
      if (state.info?.thumbnail) {
        el("coverNote").textContent = "";
        el("coverNote").title = "";
      }
    } catch (err) {
      toast(err.message || "无法更改封面目录");
    } finally {
      state.coverPending = false;
      updateCoverDir();
    }
  }

  async function saveCover() {
    const info = state.info;
    const btn = el("saveCover");
    if (!info || btn.disabled) return;
    const note = el("coverNote");
    state.coverPending = true;
    updateCoverDir();
    btn.classList.add("loading");
    note.classList.remove("failed");
    note.title = "";
    note.textContent = "正在保存封面…";
    try {
      const result = await api("/api/save-asset", {body:{
        asset_id:info.asset_id, kind:"cover", save_dir:coverDirectory()
      }});
      if (state.info !== info) return;
      note.textContent = "已保存至 " + result.path;
      note.title = result.path;
    } catch (err) {
      if (state.info !== info) return;
      note.classList.add("failed");
      note.textContent = err.message;
    } finally {
      state.coverPending = false;
      btn.classList.remove("loading");
      updateCoverDir();
    }
  }

  function renderInfo(info) {
    renderAssets(info);
    showStillOptions(info.still_frame);
    el("infoCard").classList.remove("hidden");
    el("parseError").classList.add("hidden");
    el("platformBadge").textContent = info.platform || "视频";
    el("videoTitle").textContent = info.title || "未命名视频";

    const parts = Array.isArray(info.parts) ? info.parts : [];
    const images = Array.isArray(info.images) ? info.images : [];
    const isBiliParts = parts.length > 1;
    const isImages = info.media_type === "images";
    const isPlaylist = !isImages && (!!info.is_playlist || parts.length > 1);
    if (isImages) {
      el("kindBadge").textContent = "图集 · " + images.length + " 张图片";
    } else if (info.still_frame) {
      el("kindBadge").textContent = "单图配乐";
    } else if (isBiliParts) {
      el("kindBadge").textContent = "合集 · " + parts.length + " 个分P";
    } else if (isPlaylist) {
      el("kindBadge").textContent = "播放列表 · " + (info.playlist_count || "多") + " 个视频";
    } else {
      el("kindBadge").textContent = "单视频";
    }

    const meta = [];
    if (info.uploader) meta.push(info.uploader);
    if (info.duration) meta.push("时长 " + formatDuration(info.duration));
    if (isImages) meta.push(images.length + " 张图片");
    if (isBiliParts) meta.push(parts.length + " 个分P");
    if (info.source === "bilibili") meta.push("B站直连接口");
    else if (info.source === "kuaishou") meta.push("快手移动分享页");
    else if (info.source === "sph") meta.push("视频号解析");
    else if (info.source === "douyin") meta.push("抖音作品页解析");
    else meta.push("yt-dlp");
    const metaRow = el("metaRow");
    metaRow.textContent = "";
    meta.forEach(function(text) {
      const span = document.createElement("span");
      span.className = "meta-item";
      span.textContent = text;
      metaRow.appendChild(span);
    });

    const thumbWrap = el("thumbWrap");
    const img = el("thumbImg");
    img.onload = function() { thumbWrap.classList.remove("noimg"); };
    img.onerror = function() { thumbWrap.classList.add("noimg"); };
    if (info.thumbnail && /^https?:\/\//i.test(info.thumbnail)) {
      thumbWrap.classList.add("noimg");
      img.src = info.thumbnail;
    } else {
      img.removeAttribute("src");
      thumbWrap.classList.add("noimg");
    }

    let notice = "";
    if (isImages) {
      notice = "共 " + images.length + " 张图片，将按原图保存到单独文件夹。";
    } else if (isBiliParts) {
      notice = "检测到 " + parts.length + " 个分P，请在下方勾选需要下载的内容。";
    } else if (info.is_playlist) {
      notice = "这是一个播放列表，默认下载全部内容；可在设置中勾选「只下载当前视频」。";
    }
    if (info.source === "bilibili") {
      notice += (notice ? " " : "") + "未登录通过 B站接口最高 1080P；选择浏览器 Cookie 后可尝试更高画质。";
    }
    if (info.source === "kuaishou") {
      notice += (notice ? " " : "") + (isImages
        ? "快手图集：通过移动分享页解析全部图片。"
        : "快手：通过移动分享页解析，下载平台当前提供的视频画质。");
    }
    if (info.source === "sph") {
      const via = info.resolver === "yuanbao"
        ? "元宝登录态"
        : (info.resolver === "wxxz" ? "公共解析站（免登录）" : "备用公开接口");
      notice += (notice ? " " : "") + (isImages
        ? "视频号图文：通过" + via + "解析。"
        : "视频号：通过" + via + "解析，下载平台当前提供的视频画质。");
    }
    if (info.source === "douyin") {
      let sourceNote = "仅使用抖音公开播放源，画面内原有的文字与标志会保留。";
      if (isImages) {
        sourceNote = "只保存图文展示图，跳过已知带水印的地址。";
      } else if (info.still_frame) {
        sourceNote = "已识别单图配乐。图片截自公开播放源，清晰度以视频为准。";
      } else if (info.preview_unavailable) {
        sourceNote = "单图配乐检测未完成。可重新解析，或直接下载公开播放源的视频。";
      }
      notice += (notice ? " " : "") + "通道 B · " + sourceNote;
    }
    el("infoNotice").textContent = notice;

    const partsWrap = el("partsWrap");
    const list = el("partsList");
    list.textContent = "";
    state.selectedParts = new Set();
    state.selectedImages = new Set();
    if (isImages) {
      partsWrap.classList.add("hidden");
    } else if (isBiliParts) {
      partsWrap.classList.remove("hidden");
      parts.forEach(function(part) {
        const label = document.createElement("label");
        label.className = "part-item";
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.value = String(part.index);
        const no = document.createElement("span");
        no.className = "part-no";
        no.textContent = "P" + String(part.index).padStart(2, "0");
        const title = document.createElement("span");
        title.className = "part-title";
        title.textContent = part.title || ("P" + part.index);
        title.title = part.title || "";
        const dur = document.createElement("span");
        dur.className = "part-dur";
        dur.textContent = formatDuration(part.duration || 0);
        label.appendChild(cb);
        label.appendChild(no);
        label.appendChild(title);
        label.appendChild(dur);
        cb.addEventListener("change", function() {
          const index = Number(cb.value);
          if (cb.checked) state.selectedParts.add(index);
          else state.selectedParts.delete(index);
          label.classList.toggle("checked", cb.checked);
          updatePartsCount();
        });
        const selectDefault = info.current_page ? Number(part.index) === Number(info.current_page) : true;
        cb.checked = selectDefault;
        if (selectDefault) state.selectedParts.add(part.index);
        label.classList.toggle("checked", selectDefault);
        list.appendChild(label);
      });
      updatePartsCount();
    } else {
      partsWrap.classList.add("hidden");
      if (parts.length === 1) state.selectedParts.add(parts[0].index);
    }

    const imagesWrap = el("imagesWrap");
    const imagesList = el("imagesList");
    imagesList.textContent = "";
    if (isImages) {
      imagesWrap.classList.remove("hidden");
      images.forEach(function(image, index) {
        const url = typeof image === "string" ? image : ((image && image.url) || "");
        const number = Number((image && image.index) ? image.index : (index + 1));
        const box = document.createElement("label");
        box.className = "image-thumb selected";
        const picture = document.createElement("img");
        picture.loading = "lazy";
        picture.referrerPolicy = "no-referrer";
        picture.alt = "图片 " + number;
        picture.onload = function() { box.classList.remove("noimg"); };
        picture.onerror = function() { box.classList.add("noimg"); };
        if (url && /^https?:\/\//i.test(url)) picture.src = url;
        const label = document.createElement("span");
        label.className = "image-index";
        label.textContent = String(number).padStart(2, "0");
        const check = document.createElement("input");
        check.type = "checkbox";
        check.className = "image-check";
        check.value = String(number);
        check.checked = true;
        check.addEventListener("change", function() {
          const selectedNumber = Number(check.value);
          if (check.checked) state.selectedImages.add(selectedNumber);
          else state.selectedImages.delete(selectedNumber);
          box.classList.toggle("selected", check.checked);
          box.classList.toggle("unselected", !check.checked);
          updateImageCount();
        });
        box.appendChild(picture);
        box.appendChild(label);
        box.appendChild(check);
        imagesList.appendChild(box);
        state.selectedImages.add(number);
      });
      updateImageCount();
    } else {
      imagesWrap.classList.add("hidden");
    }
    updateDownloadLabel();

    el("currentOnlyRow").classList.toggle("hidden", !(info.is_playlist && !isBiliParts));
    el("currentOnly").checked = false;
    if (isBiliParts) {
      updatePartsCount();
    } else if (isImages) {
      updateImageCount();
    } else {
      el("downloadBtn").disabled = false;
    }
    if (!state.busy) {
      el("statusLine").textContent = "已解析，等待开始下载";
      el("statusLine").style.color = "";
      el("statusSub").textContent = isImages
        ? ("共 " + images.length + " 张图片")
        : (isBiliParts ? ("共 " + parts.length + " 个分P") : "");
    }
    updateQualityHint();
  }

  async function onPaste() {
    try {
      const text = await navigator.clipboard.readText();
      if (!text) { toast("剪贴板为空"); return; }
      el("urlInput").value = text.trim();
      invalidateInfo();
      el("urlInput").focus();
    } catch (e) {
      toast("请点击输入框后按 Ctrl+V 粘贴");
      el("urlInput").focus();
    }
  }

  async function onParse(retryBrowser = "") {
    if (state.busy || el("parseBtn").disabled) return;
    const input = el("urlInput").value.trim();
    if (!input) { toast("先粘贴一个视频链接"); el("urlInput").focus(); return; }
    const browser = retryBrowser || el("cookiesSelect").value;
    invalidateInfo();
    setParseLoading(true);
    try {
      const result = await api("/api/info", {
        method: "POST",
        body: { url: input, cookies: browser }
      });
      if (input !== el("urlInput").value.trim()) return;
      state.info = result.info;
      state.info.retryBrowser = retryBrowser;
      const badge = el("ytBrowserBadge");
      badge.classList.toggle("hidden", !retryBrowser);
      if (retryBrowser) {
        const opt = Array.from(el("ytBrowser").options).find(o => o.value === browser);
        badge.textContent = browser === "none" ? "本次匿名" : "本次使用 " + opt.text;
      }
      renderInfo(result.info);
      saveConfigSoon();
    } catch (e) {
      if (input !== el("urlInput").value.trim()) return;
      if (e.verification) showVerification(e.verification, e.message, browser);
      else showParseError(e.message || "解析失败");
    } finally {
      setParseLoading(false);
    }
  }

  function setDownloading(flag) {
    state.busy = flag;
    el("downloadBtn").disabled = flag || !state.info;
    el("downloadBtn").classList.toggle("loading", flag);
    el("parseBtn").disabled = flag;
    el("urlInput").disabled = flag;
    el("pasteBtn").disabled = flag;
    el("qualitySelect").disabled = flag;
    el("stillOptions").disabled = flag;
    el("cookiesSelect").disabled = flag;
    el("saveDir").disabled = flag;
    el("pickBtn").disabled = flag;
    el("imagesSelectAllBtn").disabled = flag;
    el("imagesSelectNoneBtn").disabled = flag;
    el("selectAllBtn").disabled = flag;
    el("selectNoneBtn").disabled = flag;
    el("currentOnly").disabled = flag;
    document.querySelectorAll("#imagesList input[type=checkbox], #partsList input[type=checkbox]").forEach(function(cb) {
      cb.disabled = flag;
    });
    el("cancelBtn").classList.toggle("hidden", !flag);
    el("cancelBtn").disabled = flag && !state.taskId;
    if (!flag && state.info && state.info.media_type === "images") {
      updateImageCount();
    }
    if (!flag && state.info && (state.info.parts || []).length > 1) {
      updatePartsCount();
    }
  }

  function resetProgress(text) {
    el("progressFill").style.width = "0%";
    el("progressFill").classList.remove("active");
    el("percentText").textContent = "0%";
    el("speedText").textContent = "";
    el("etaText").textContent = "";
    el("currentFile").textContent = "";
    el("statusLine").textContent = text || "";
    el("statusLine").style.color = "";
    el("statusSub").textContent = "";
  }

  function cleanStat(value) {
    if (!value) return "";
    const text = String(value).trim();
    if (/^(N\/?A|unknown)$/i.test(text)) return "";
    if (/unknown/i.test(text)) return "";
    return text;
  }

  function stateLabel(s) {
    return ({ queued: "准备中", running: "处理中", done: "已完成", error: "下载失败", canceled: "已取消" })[s] || "处理中";
  }

  function updateLogs(logs) {
    const box = el("logBox");
    if (logs.length === state.lastLogCount) return;
    if (state.logOffset > logs.length) state.logOffset = 0;
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    box.textContent = logs.slice(state.logOffset).join("\n");
    if (atBottom) box.scrollTop = box.scrollHeight;
    state.lastLogCount = logs.length;
  }

  function renderTask(task) {
    const percent = Math.max(0, Math.min(100, Number(task.percent || 0)));
    el("progressFill").style.width = percent.toFixed(1) + "%";
    const active = task.state === "running" || task.state === "queued";
    el("progressFill").classList.toggle("active", active);
    el("percentText").textContent = Math.round(percent) + "%";
    const speed = cleanStat(task.speed);
    const eta = cleanStat(task.eta);
    el("speedText").textContent = speed ? "速度 " + speed : "";
    el("etaText").textContent = eta ? "剩余 " + eta : "";
    el("currentFile").textContent = task.current || "";
    el("statusLine").textContent = task.phase || stateLabel(task.state);
    el("statusLine").style.color = task.state === "error" ? "#ff9ba5" : "";
    const sub = [];
    if (task.item_total > 1) sub.push("第 " + task.item_index + "/" + task.item_total + " 个");
    if (task.error) sub.push(task.error);
    el("statusSub").textContent = sub.join(" · ");
    updateLogs(task.logs || []);
  }

  async function pollTaskOnce() {
    if (!state.taskId) return;
    try {
      const result = await api("/api/task/" + state.taskId, { method: "GET" });
      const task = result.task;
      renderTask(task);
      if (task.finished) {
        onTaskFinished(task);
        return;
      }
    } catch (e) {
      if (e.status === 404) {
        onTaskFinished({ state: "lost", error: "本地服务找不到这个任务，请先检查保存目录。" });
        return;
      }
      el("statusSub").textContent = "状态获取失败：" + (e.message || "本地服务可能已停止");
    }
    state.pollTimer = setTimeout(pollTaskOnce, 500);
  }

  function onTaskFinished(task) {
    state.taskId = null;
    state.lastLogCount = 0;
    state.logOffset = 0;
    setDownloading(false);
    el("progressFill").classList.remove("active");
    if (task.state === "done") {
      el("statusLine").textContent = "✓ 下载完成";
      el("statusLine").style.color = "";
      el("statusSub").textContent = "已保存到 " + (task.save_dir || el("saveDir").value);
      el("progressFill").style.width = "100%";
      el("percentText").textContent = "100%";
      el("speedText").textContent = "";
      el("etaText").textContent = "";
      toast("下载完成", 2600);
    } else if (task.state === "partial" || task.state === "lost") {
      el("statusLine").textContent = task.state === "partial" ? "部分完成" : "任务状态丢失";
      el("statusLine").style.color = "#ffce8b";
      el("statusSub").textContent = task.error;
      el("speedText").textContent = "";
      el("etaText").textContent = "";
      toast(task.error, 4200);
    } else if (task.state === "canceled") {
      el("statusLine").textContent = "已取消";
      el("statusLine").style.color = "";
      el("statusSub").textContent = "";
      toast("已取消下载");
    } else {
      if (task.verification) {
        const browser = state.info?.retryBrowser || el("cookiesSelect").value;
        const title = state.info?.title || "";
        invalidateInfo();
        showVerification({ ...task.verification, title }, task.error, browser);
        el("ytCheck").scrollIntoView({ block: "nearest" });
        return;
      }
      el("statusLine").textContent = "下载失败";
      el("statusLine").style.color = "#ff9ba5";
      el("statusSub").textContent = task.error || "请查看运行日志";
      toast(task.error || "下载失败", 3600);
    }
  }

  async function onDownload() {
    if (state.busy) return;
    if (!state.info) { toast("请先解析视频链接"); return; }
    const rawInput = el("urlInput").value.trim();
    const input = (state.info.source === "douyin" && state.info.canonical_url)
      ? state.info.canonical_url
      : rawInput;
    const saveDir = el("saveDir").value.trim();
    if (!input) { toast("链接为空"); return; }
    if (!saveDir) { toast("请填写保存目录"); return; }
    let parts = [];
    const infoParts = state.info.parts || [];
    if (infoParts.length > 1) {
      parts = Array.from(state.selectedParts).sort(function(a, b) { return a - b; });
      if (!parts.length) { toast("请至少选择一个分P"); return; }
    } else if (infoParts.length === 1) {
      parts = [infoParts[0].index];
    }
    let imageIndices = null;
    if (state.info.media_type === "images") {
      imageIndices = Array.from(state.selectedImages).sort(function(a, b) { return a - b; });
      if (!imageIndices.length) { toast("请至少选择一张图片"); return; }
    }

    el("parseError").classList.add("hidden");
    el("logBox").textContent = "";
    state.logOffset = 0;
    state.lastLogCount = 0;
    resetProgress("准备中…");
    setDownloading(true);
    el("statusLine").textContent = "准备中…";
    el("statusSub").textContent = "正在连接本地服务…";
    try {
      const result = await api("/api/download", {
        method: "POST",
        body: {
          url: input,
          media_type: state.info.media_type || "video",
          quality: state.info.media_type === "images" ? "best" : el("qualitySelect").value,
          save_as: selectedFormat(),
          cookies: state.info.retryBrowser || el("cookiesSelect").value,
          temporary_browser: !!state.info.retryBrowser,
          save_dir: saveDir,
          parts: parts,
          current_only: el("currentOnly").checked,
          image_indices: imageIndices
        }
      });
      state.taskId = result.task_id;
      el("cancelBtn").disabled = false;
      state.pollTimer = setTimeout(pollTaskOnce, 250);
    } catch (e) {
      setDownloading(false);
      el("statusLine").textContent = "启动失败";
      el("statusSub").textContent = e.message || "";
      toast(e.message || "启动下载失败", 3200);
    }
  }

  async function onCancel() {
    if (!state.taskId) return;
    const id = state.taskId;
    el("cancelBtn").disabled = true;
    try {
      await api("/api/task/" + id + "/cancel", { method: "POST", body: {} });
      if (id !== state.taskId) return;
      el("statusLine").textContent = "正在取消…";
    } catch (e) {
      if (id !== state.taskId) return;
      toast(e.message || "取消失败");
      el("cancelBtn").disabled = false;
    }
  }

  function onClearLog() {
    state.logOffset = state.lastLogCount;
    el("logBox").textContent = "";
  }

  async function onPickFolder() {
    const btn = el("pickBtn");
    if (btn.disabled) return;
    btn.disabled = true;
    btn.classList.add("loading");
    btn.textContent = "选择中";
    try {
      const result = await api("/api/pick-folder", {
        method: "POST",
        body: { initial: el("saveDir").value.trim() }
      });
      if (result.path) {
        el("saveDir").value = result.path;
        updateCoverDir();
        saveConfigSoon();
      }
    } catch (e) {
      toast(e.message || "无法打开文件夹选择窗口，请手动输入路径");
    } finally {
      btn.disabled = false;
      btn.classList.remove("loading");
      btn.textContent = "选择文件夹";
    }
  }

  async function onOpenFolder() {
    const path = el("saveDir").value.trim();
    if (!path) { toast("请先填写保存目录"); return; }
    try {
      await api("/api/open-folder", { method: "POST", body: { path: path } });
    } catch (e) {
      toast(e.message || "打开文件夹失败");
    }
  }

  async function onQuit() {
    if (state.busy) { toast("请先等待下载结束或取消当前下载"); return; }
    if (!confirm("退出本地下载服务？")) return;
    try {
      await api("/api/shutdown", { method: "POST", body: {} });
      setService(false, "本地服务已停止");
      showOffline("工具已退出", "本地服务已停止，可以关闭此窗口；下次使用请双击桌面上的「视频下载工具」快捷方式。");
      el("retryBtn").classList.add("hidden");
      try { window.close(); } catch (e) {}
    } catch (e) {
      toast(e.message || "退出失败");
    }
  }

  function updateSphUi(data) {
    data = data || {};
    state.sph = data;
    const statusEl = el("sphLoginStatus");
    const loginBtn = el("sphLoginBtn");
    const logoutBtn = el("sphLogoutBtn");
    const status = data.status || "idle";
    statusEl.classList.remove("ok", "err");
    clearTimeout(state.sphPollTimer);
    state.sphPollTimer = null;

    if (status === "running") {
      statusEl.textContent = "等待扫码登录…";
      loginBtn.disabled = true;
      loginBtn.textContent = "等待扫码";
      logoutBtn.classList.add("hidden");
      state.sphPollTimer = setTimeout(refreshSphStatus, 1500);
      return;
    }

    loginBtn.disabled = false;
    loginBtn.textContent = data.has_cookie ? "重新登录" : "扫码登录";
    logoutBtn.classList.toggle("hidden", !data.has_cookie);
    if (status === "error" || status === "timeout") {
      statusEl.textContent = data.message || "登录未完成";
      statusEl.classList.add("err");
      if (data.has_cookie) {
        statusEl.classList.remove("err");
        statusEl.classList.add("ok");
        statusEl.textContent = "已登录（元宝）";
      }
      return;
    }
    if (data.has_cookie) {
      statusEl.textContent = "已登录（元宝）";
      statusEl.classList.add("ok");
    } else {
      statusEl.textContent = "未登录";
    }
  }

  async function refreshSphStatus() {
    try {
      const result = await api("/api/sph/status", { method: "GET" });
      updateSphUi(result);
    } catch (e) {
      // Keep the current display; the service watcher handles offline state.
    }
  }

  async function onSphLogin() {
    try {
      el("sphLoginStatus").textContent = "正在打开登录窗口…";
      el("sphLoginBtn").disabled = true;
      const result = await api("/api/sph/login", { method: "POST", body: {} });
      updateSphUi(result);
      toast("已打开 Edge 登录窗口，请用微信扫码登录元宝", 3600);
    } catch (e) {
      el("sphLoginStatus").textContent = e.message || "无法打开登录窗口";
      el("sphLoginStatus").classList.add("err");
      el("sphLoginBtn").disabled = false;
      toast(e.message || "无法打开登录窗口", 3600);
      refreshSphStatus();
    }
  }

  async function onSphLogout() {
    if (!confirm("清除视频号登录态？")) return;
    try {
      await api("/api/sph/logout", { method: "POST", body: {} });
      refreshSphStatus();
      toast("已清除视频号登录态");
    } catch (e) {
      toast(e.message || "清除失败");
    }
  }

  async function onSphCookieSave() {
    const value = el("sphCookieInput").value.trim();
    if (!value) { toast("请粘贴元宝 Cookie"); return; }
    try {
      await api("/api/sph/cookie", { method: "POST", body: { cookie: value } });
      el("sphCookieInput").value = "";
      refreshSphStatus();
      toast("Cookie 已保存");
    } catch (e) {
      toast(e.message || "Cookie 无法保存", 3600);
    }
  }

  function bindEvents() {
    bindWallpaper();
    el("copyCaption").addEventListener("click", copyCaption);
    el("saveCover").addEventListener("click", saveCover);
    el("pickCoverDir").addEventListener("click", () => chooseCoverDir(false));
    el("resetCoverDir").addEventListener("click", () => chooseCoverDir(true));
    el("pasteBtn").addEventListener("click", onPaste);
    el("parseBtn").addEventListener("click", () => onParse());
    for (const option of el("cookiesSelect").options) el("ytBrowser").add(option.cloneNode(true));
    el("ytRetry").addEventListener("click", () => onParse(el("ytBrowser").value));
    el("urlInput").addEventListener("input", invalidateInfo);
    el("stillOptions").addEventListener("change", updateDownloadLabel);
    el("urlInput").addEventListener("keydown", function(e) {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        onParse();
      }
    });
    el("selectAllBtn").addEventListener("click", function() { setAllParts(true); });
    el("selectNoneBtn").addEventListener("click", function() { setAllParts(false); });
    el("imagesSelectAllBtn").addEventListener("click", function() { setAllImages(true); });
    el("imagesSelectNoneBtn").addEventListener("click", function() { setAllImages(false); });
    el("qualitySelect").addEventListener("change", function() { updateQualityHint(); saveConfigSoon(); });
    el("cookiesSelect").addEventListener("change", function() {
      invalidateInfo();
      updateQualityHint();
      saveConfigSoon();
    });
    el("saveDir").addEventListener("input", updateCoverDir);
    el("saveDir").addEventListener("change", saveConfigSoon);
    el("pickBtn").addEventListener("click", onPickFolder);
    el("openDirBtn").addEventListener("click", onOpenFolder);
    el("downloadBtn").addEventListener("click", onDownload);
    el("cancelBtn").addEventListener("click", onCancel);
    el("clearLogBtn").addEventListener("click", onClearLog);
    el("quitBtn").addEventListener("click", onQuit);
    el("sphLoginBtn").addEventListener("click", onSphLogin);
    el("sphLogoutBtn").addEventListener("click", onSphLogout);
    el("sphCookieSaveBtn").addEventListener("click", onSphCookieSave);
  }

  async function init() {
    el("retryBtn").classList.remove("hidden");
    el("retryBtn").addEventListener("click", function() { location.reload(); });

    if (location.protocol === "file:" || !/^[0-9a-f]{48}$/.test(TOKEN)) {
      setService(false, "未连接");
      showOffline(
        "请通过桌面快捷方式打开",
        "当前是静态 HTML 文件，解析和下载需要本地服务。\n请双击桌面上的「视频下载工具」快捷方式。"
      );
      return;
    }

    bindEvents();
    try {
      const status = await api("/api/status");
      hideOffline();
      state.serviceOnline = true;
      setService(true, "v" + status.app_version + " · 已连接");
      const cfg = status.config || {};
      restoreWallpaper(cfg.wallpaper, status.has_wallpaper);
      if (cfg.save_dir) el("saveDir").value = cfg.save_dir;
      state.coverDir = cfg.cover_dir || "";
      updateCoverDir();
      if (cfg.quality) el("qualitySelect").value = cfg.quality;
      if (cfg.cookies) el("cookiesSelect").value = cfg.cookies;
      updateQualityHint();
      updateSphUi(status.sph || {});
      if (status.sph && status.sph.status === "running") {
        refreshSphStatus();
      }
      if (!status.tools || !status.tools.yt_dlp) toast("未找到 yt-dlp，B站以外站点无法下载", 3600);
      if (!status.tools || !status.tools.ffmpeg) toast("未找到 ffmpeg，合并和音频功能可能不可用", 3600);
      watchService();
    } catch (e) {
      state.serviceOnline = false;
      setService(false, "未连接");
      showOffline("无法连接本地服务", "请重新双击桌面上的「视频下载工具」快捷方式。\n" + (e.message || ""));
      watchService();
    }
  }

  document.addEventListener("DOMContentLoaded", init);
