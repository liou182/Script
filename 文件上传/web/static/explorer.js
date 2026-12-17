(function () {
  "use strict";

  var app = document.getElementById("explorer");
  if (!app) {
    return;
  }

  var csrf = app.getAttribute("data-csrf") || "";
  var treeEl = document.getElementById("tree");
  var rowsEl = document.getElementById("rows");
  var crumbEl = document.getElementById("crumb");
  var statusEl = document.getElementById("status");
  var bannerEl = document.getElementById("upload-banner");
  var barEl = document.getElementById("bar");
  var labelEl = document.getElementById("upload-label");
  var percentEl = document.getElementById("upload-percent");
  var upBtn = document.getElementById("btn-up");
  var fileInput = document.getElementById("file-input");
  var folderInput = document.getElementById("folder-input");

  var state = { path: "", busy: false };
  var clipboard = [];
  var pasteBtn = document.getElementById("btn-paste");
  var checkAll = document.getElementById("check-all");
  var deleteBtn = document.getElementById("btn-delete-selected");

  function updatePaste() {
    pasteBtn.disabled = clipboard.length === 0 || state.busy;
  }

  function selectedPaths() {
    var paths = [];
    Array.prototype.forEach.call(rowsEl.querySelectorAll(".row-check"), function (box) {
      if (box.checked) {
        paths.push(box.getAttribute("data-path"));
      }
    });
    return paths;
  }

  function updateSelection() {
    var boxes = rowsEl.querySelectorAll(".row-check");
    var count = selectedPaths().length;
    deleteBtn.disabled = count === 0 || state.busy;
    checkAll.checked = boxes.length > 0 && count === boxes.length;
    checkAll.indeterminate = count > 0 && count < boxes.length;
  }

  var ctxEl = document.getElementById("ctx-menu");
  var tableWrap = document.querySelector(".table-wrap");

  function hideMenu() {
    ctxEl.hidden = true;
  }

  function showMenu(x, y, items) {
    ctxEl.textContent = "";
    items.forEach(function (item) {
      if (item.sep) {
        ctxEl.appendChild(el("div", "ctx-sep"));
        return;
      }
      var btn = el("button", "ctx-item" + (item.danger ? " danger" : ""), item.label);
      btn.type = "button";
      btn.disabled = !!item.disabled;
      btn.addEventListener("click", function () {
        hideMenu();
        item.action();
      });
      ctxEl.appendChild(btn);
    });
    ctxEl.hidden = false;
    var rect = ctxEl.getBoundingClientRect();
    var left = Math.min(x, window.innerWidth - rect.width - 8);
    var top = Math.min(y, window.innerHeight - rect.height - 8);
    ctxEl.style.left = Math.max(8, left) + "px";
    ctxEl.style.top = Math.max(8, top) + "px";
  }

  document.addEventListener("click", hideMenu);
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape") {
      hideMenu();
    }
  });
  document.addEventListener("scroll", hideMenu, true);
  window.addEventListener("resize", hideMenu);
  window.addEventListener("blur", hideMenu);
  document.addEventListener("contextmenu", function (event) {
    if (!event.defaultPrevented) {
      hideMenu();
    }
  });

  function copyToClipboard(paths) {
    if (paths.length === 0) {
      return;
    }
    clipboard = paths.slice();
    updatePaste();
    setStatus("已复制 " + paths.length + " 项，进入目标文件夹后点击「粘贴」");
  }

  function downloadFile(rel) {
    window.location.href = "/download?path=" + encodeURIComponent(rel);
  }

  function renameItem(rel, name) {
    var newName = window.prompt("重命名为", name);
    if (!newName || newName === name) {
      return;
    }
    mutate("/api/rename", { path: rel, new_name: newName }, "已重命名为 " + newName);
  }

  function deleteItems(paths) {
    if (paths.length === 0) {
      return;
    }
    var tip = paths.length === 1
      ? "确认删除「" + paths[0] + "」？"
      : "确认删除选中的 " + paths.length + " 项？";
    if (!window.confirm(tip + "文件夹会连同其中内容一起删除。")) {
      return;
    }
    request("/api/delete", { json: { paths: paths } }).then(function (data) {
      setStatus("已删除 " + (data.deleted || 0) + " 项");
      load(state.path);
      loadTree();
    }).catch(function (err) {
      setStatus("删除失败：" + err.message);
    });
  }

  function pasteInto() {
    if (clipboard.length === 0 || state.busy) {
      return;
    }
    request("/api/copy", { json: { paths: clipboard, dest: state.path } }).then(function (data) {
      setStatus("已粘贴 " + (data.copied || 0) + " 项");
      load(state.path);
      loadTree();
    }).catch(function (err) {
      setStatus("粘贴失败：" + err.message);
    });
  }

  function promptMkdir() {
    var name = window.prompt("新建文件夹名称");
    if (!name) {
      return;
    }
    mutate("/api/mkdir", { path: state.path, name: name }, "已创建文件夹 " + name);
  }

  tableWrap.addEventListener("contextmenu", function (event) {
    if (event.target.closest("tr")) {
      return;
    }
    event.preventDefault();
    showMenu(event.clientX, event.clientY, [
      { label: "上传文件", action: function () { fileInput.click(); } },
      { label: "上传文件夹", action: function () { folderInput.click(); } },
      { label: "新建文件夹", action: promptMkdir },
      { sep: true },
      { label: "粘贴", action: pasteInto, disabled: clipboard.length === 0 },
      { label: "刷新", action: function () { load(state.path); loadTree(); } }
    ]);
  });

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) {
      node.className = cls;
    }
    if (text !== undefined && text !== null) {
      node.textContent = text;
    }
    return node;
  }

  function joinPath(dir, name) {
    return dir ? dir + "/" + name : name;
  }

  function request(url, options) {
    options = options || {};
    if (options.json) {
      options.method = options.method || "POST";
      options.headers = {
        "Content-Type": "application/json",
        "X-CSRF-Token": csrf
      };
      options.body = JSON.stringify(options.json);
    }
    return fetch(url, options).then(function (res) {
      return res.text().then(function (text) {
        var data = {};
        if (text) {
          try {
            data = JSON.parse(text);
          } catch (e) {
            data = {};
          }
        }
        if (!res.ok) {
          throw new Error(data.error || ("请求失败（HTTP " + res.status + "）"));
        }
        return data;
      });
    });
  }

  function setStatus(text) {
    statusEl.textContent = text || "";
  }

  function setProgress(percent, label) {
    var value, stopped;
    if (percent === -1) {
      stopped = true;
      value = 0;
      barEl.classList.add("stopped");
      barEl.classList.remove("done");
      percentEl.textContent = "已停止";
    } else {
      barEl.classList.remove("stopped", "done");
      value = Math.max(0, Math.min(100, percent));
      if (percent >= 100) {
        barEl.classList.add("done");
      }
      percentEl.textContent = value + "%";
    }
    barEl.style.width = value + "%";
    if (label !== undefined) {
      labelEl.textContent = label;
    }
  }

  function load(path) {
    request("/api/list?path=" + encodeURIComponent(path)).then(function (data) {
      state.path = data.path || "";
      upBtn.disabled = state.path === "";
      renderCrumb();
      renderRows(data.entries || []);
      markTree();
      updatePaste();
      updateSelection();
    }).catch(function (err) {
      setStatus("加载失败：" + err.message);
    });
  }

  function loadTree() {
    request("/api/tree").then(function (data) {
      treeEl.textContent = "";
      treeEl.appendChild(treeItem("主目录", ""));
      appendTree(treeEl, data.tree || []);
      markTree();
    }).catch(function () {
      /* 目录树加载失败不影响主列表 */
    });
  }

  var ICON_FOLDER = '<svg viewBox="0 0 24 24" aria-hidden="true">' +
    '<path fill="currentColor" d="M3 6.2c0-.9.7-1.6 1.6-1.6h4.2c.5 0 1 .25 1.3.67l.86 1.2h9.1c.9 0 1.6.7 1.6 1.6v9.7c0 .9-.7 1.6-1.6 1.6H4.6c-.9 0-1.6-.7-1.6-1.6V6.2Z"/>' +
    '</svg>';
  var ICON_FILE = '<svg viewBox="0 0 24 24" aria-hidden="true">' +
    '<path fill="currentColor" d="M6.5 2.8h6.9l5.1 5.1v13.3H6.5V2.8Z"/>' +
    '<path fill="#0f1622" fill-opacity=".28" d="M13.4 2.8v5.1h5.1l-5.1-5.1Z"/>' +
    '</svg>';

  function iconHTML(isDir) {
    return '<span class="ico ' + (isDir ? "dir" : "file") + '">' +
      (isDir ? ICON_FOLDER : ICON_FILE) + '</span>';
  }

  function treeItem(name, path) {
    var li = el("li");
    var btn = el("button", "tree-item");
    btn.type = "button";
    btn.innerHTML = iconHTML(true) + '<span class="tree-label"></span>';
    btn.lastChild.textContent = name;
    btn.setAttribute("data-path", path);
    if (path === "") {
      btn.id = "tree-root";
    }
    btn.addEventListener("click", function (event) {
      // 点击按钮主体（文字+图标）加载目录；shift+点击或点击箭头切换收缩
      if (event.shiftKey || event.target.classList.contains("tree-toggle")) {
        toggleCollapse(li);
      } else {
        load(path);
      }
    });
    li.appendChild(btn);
    return li;
  }

  function toggleCollapse(li) {
    li.classList.toggle("open");
  }

  function appendTree(container, nodes) {
    nodes.forEach(function (node) {
      var li = treeItem(node.name, node.path);
      if (node.children && node.children.length > 0) {
        // 加折叠箭头，点击时只切换收缩（不触发 load）
        var btn = li.firstChild;
        var caret = el("span", "tree-toggle");
        caret.setAttribute("role", "button");
        caret.setAttribute("aria-label", "展开或折叠");
        // 插到图标前面，用 before 方式确保在最左侧
        btn.insertBefore(caret, btn.firstChild);
        caret.addEventListener("click", function (ev) {
          ev.stopPropagation();
          ev.preventDefault();
          toggleCollapse(li);
        });
        var ul = el("ul");
        appendTree(ul, node.children);
        li.appendChild(ul);
        li.classList.add("open"); // 默认展开
      }
      container.appendChild(li);
    });
  }

  function markTree() {
    Array.prototype.forEach.call(treeEl.querySelectorAll(".tree-item"), function (btn) {
      btn.classList.toggle("active", btn.getAttribute("data-path") === state.path);
    });
    // 自动展开当前路径的祖先链，方便用户定位
    var path = state.path || "";
    if (path) {
      var parts = path.split("/");
      var acc = "";
      parts.forEach(function (seg) {
        acc = acc ? acc + "/" + seg : seg;
        var btn = treeEl.querySelector('.tree-item[data-path="' + acc + '"]');
        if (btn) {
          var li = btn.parentElement;
          while (li && li.tagName === "LI") {
            li.classList.add("open");
            li = li.parentElement ? li.parentElement.closest("li") : null;
          }
        }
      });
    }
  }

  function renderCrumb() {
    crumbEl.textContent = "";
    crumbEl.appendChild(crumbButton("主目录", ""));
    var acc = "";
    (state.path ? state.path.split("/") : []).forEach(function (seg) {
      crumbEl.appendChild(el("span", "sep", "/"));
      acc = acc ? acc + "/" + seg : seg;
      crumbEl.appendChild(crumbButton(seg, acc));
    });
  }

  function crumbButton(text, path) {
    var btn = el("button", path === state.path ? "current" : "", text);
    btn.type = "button";
    btn.addEventListener("click", function () {
      load(path);
    });
    return btn;
  }

  function fileType(name, isDir) {
    if (isDir) {
      return "文件夹";
    }
    var dot = name.lastIndexOf(".");
    if (dot <= 0 || dot === name.length - 1) {
      return "文件";
    }
    return name.slice(dot + 1).toUpperCase() + " 文件";
  }

  function renderRows(entries) {
    rowsEl.textContent = "";
    if (entries.length === 0) {
      var tr = el("tr");
      var td = el("td", "empty", "此文件夹为空");
      td.colSpan = 6;
      tr.appendChild(td);
      rowsEl.appendChild(tr);
      return;
    }
    entries.forEach(function (entry) {
      rowsEl.appendChild(buildRow(entry));
    });
    updateSelection();
  }

  function buildRow(entry) {
    var tr = el("tr", "row");
    var rel = joinPath(state.path, entry.name);

    var checkTd = el("td", "col-check");
    var box = document.createElement("input");
    box.type = "checkbox";
    box.className = "row-check";
    box.setAttribute("data-path", rel);
    box.addEventListener("change", updateSelection);
    checkTd.appendChild(box);
    tr.appendChild(checkTd);

    var nameTd = el("td");
    var cell = el("div", "name-cell" + (entry.is_dir ? " dir" : ""));
    cell.innerHTML = iconHTML(entry.is_dir) + '<span class="name-text"></span>';
    cell.lastChild.textContent = entry.name;
    if (entry.is_dir) {
      cell.title = "双击进入";
      cell.addEventListener("dblclick", function () {
        load(rel);
      });
    } else {
      cell.title = entry.name;
    }
    nameTd.appendChild(cell);
    tr.appendChild(nameTd);

    tr.appendChild(el("td", "num", entry.is_dir ? "—" : entry.size_text));
    tr.appendChild(el("td", null, fileType(entry.name, entry.is_dir)));
    tr.appendChild(el("td", null, entry.mod_time));

    var ops = el("div", "row-ops");
    if (entry.is_dir) {
      ops.appendChild(actionButton("打开", function () {
        load(rel);
      }));
    } else {
      ops.appendChild(actionButton("下载", function () {
        downloadFile(rel);
      }));
    }
    ops.appendChild(actionButton("复制", function () {
      copyToClipboard([rel]);
    }));
    ops.appendChild(actionButton("重命名", function () {
      renameItem(rel, entry.name);
    }));
    ops.appendChild(actionButton("删除", function () {
      deleteItems([rel]);
    }));

    var opsTd = el("td");
    opsTd.appendChild(ops);
    tr.appendChild(opsTd);

    tr.addEventListener("contextmenu", function (event) {
      event.preventDefault();
      event.stopPropagation();
      if (!box.checked) {
        Array.prototype.forEach.call(rowsEl.querySelectorAll(".row-check"), function (cb) {
          cb.checked = cb.getAttribute("data-path") === rel;
        });
        updateSelection();
      }
      var targets = selectedPaths();
      var single = targets.length === 1;
      showMenu(event.clientX, event.clientY, [
        entry.is_dir
          ? { label: "打开", action: function () { load(rel); } }
          : { label: "下载", action: function () { downloadFile(rel); } },
        {
          label: targets.length > 1 ? "复制选中 " + targets.length + " 项" : "复制",
          action: function () { copyToClipboard(targets); }
        },
        { label: "粘贴到此处", action: pasteInto, disabled: clipboard.length === 0 },
        { sep: true },
        { label: "重命名", action: function () { renameItem(rel, entry.name); }, disabled: !single },
        {
          label: "删除" + (targets.length > 1 ? " " + targets.length + " 项" : ""),
          action: function () { deleteItems(targets); },
          danger: true
        }
      ]);
    });
    return tr;
  }

  function actionButton(text, handler) {
    var btn = el("button", "btn small", text);
    btn.type = "button";
    btn.addEventListener("click", handler);
    return btn;
  }

  function mutate(url, body, okText) {
    request(url, { json: body }).then(function () {
      setStatus(okText);
      load(state.path);
      loadTree();
    }).catch(function (err) {
      setStatus("操作失败：" + err.message);
    });
  }

  document.getElementById("btn-refresh").addEventListener("click", function () {
    load(state.path);
    loadTree();
  });

  document.getElementById("btn-mkdir").addEventListener("click", promptMkdir);

  pasteBtn.addEventListener("click", pasteInto);

  checkAll.addEventListener("change", function () {
    Array.prototype.forEach.call(rowsEl.querySelectorAll(".row-check"), function (box) {
      box.checked = checkAll.checked;
    });
    updateSelection();
  });

  deleteBtn.addEventListener("click", function () {
    deleteItems(selectedPaths());
  });

  upBtn.addEventListener("click", function () {
    var segs = state.path ? state.path.split("/") : [];
    segs.pop();
    load(segs.join("/"));
  });

  document.getElementById("btn-upload").addEventListener("click", function () {
    if (!state.busy) {
      fileInput.click();
    }
  });

  document.getElementById("btn-upload-dir").addEventListener("click", function () {
    if (!state.busy) {
      folderInput.click();
    }
  });

  var queue = [];

  fileInput.addEventListener("change", function () {
    enqueue(fileInput.files, false);
    fileInput.value = "";
  });

  folderInput.addEventListener("change", function () {
    enqueue(folderInput.files, true);
    folderInput.value = "";
  });

  function enqueue(list, useRelative) {
    for (var i = 0; i < list.length; i++) {
      var file = list[i];
      var inner = useRelative && file.webkitRelativePath ? file.webkitRelativePath : file.name;
      queue.push({ file: file, rel: joinPath(state.path, inner) });
    }
    startUpload();
  }

  function startUpload() {
    if (state.busy || queue.length === 0) {
      return;
    }
    state.busy = true;
    bannerEl.hidden = false;
    setProgress(0, "准备上传…");
    updatePaste();
    updateSelection();

    var items = queue.slice();
    queue = [];
    var totalBytes = 0;
    items.forEach(function (item) {
      totalBytes += item.file.size;
    });

    var doneBytes = 0;
    var index = 0;
    var okCount = 0;
    var failures = [];
    var currentXhr = null;
    var stopped = false;

    var cancelBtn = document.getElementById("btn-cancel-upload");
    function onBeforeUnload(event) {
      if (!state.busy || stopped) {
        return;
      }
      event.preventDefault();
      event.returnValue = "文件正在上传中，关闭或刷新将中断上传。确定离开？";
      return event.returnValue;
    }
    window.addEventListener("beforeunload", onBeforeUnload);

    function cleanup() {
      window.removeEventListener("beforeunload", onBeforeUnload);
      state.busy = false;
      currentXhr = null;
      updatePaste();
      updateSelection();
      window.setTimeout(function () {
        bannerEl.hidden = true;
      }, failures.length > 0 ? 8000 : 2500);
      load(state.path);
      loadTree();
    }

    cancelBtn.disabled = false;
    cancelBtn.onclick = function () {
      if (stopped) {
        return;
      }
      stopped = true;
      cancelBtn.disabled = true;
      setProgress(0, "已停止上传，正在清理…");
      if (currentXhr) {
        try { currentXhr.abort(); } catch (e) {}
        currentXhr = null;
      }
      // 队列中剩余未开始的全部算取消
      while (index < items.length) {
        failures.push(items[index].file.name + "：已取消");
        index++;
      }
      finish(true);
    };

    function tick(loaded, item) {
      var overall = totalBytes > 0
        ? Math.min(99, Math.round(((doneBytes + loaded) / totalBytes) * 100))
        : 0;
      var filePercent = item.file.size > 0
        ? Math.round((loaded / item.file.size) * 100)
        : 100;
      setProgress(overall, "正在上传 " + (index + 1) + "/" + items.length + "：" + item.file.name);
      setStatus("正在上传 " + (index + 1) + "/" + items.length + "：" + item.file.name + "（" + filePercent + "%）");
    }

    function finish(userStopped) {
      var msg;
      if (userStopped) {
        msg = "上传已停止：成功 " + okCount + " 个文件";
      } else {
        msg = "上传完成：成功 " + okCount + " 个文件";
      }
      if (failures.length > 0) {
        msg += "，失败 " + failures.length + " 个";
      }
      setProgress(userStopped ? -1 : 100, msg);
      setStatus(msg);
      if (failures.length > 0) {
        window.alert(failures.join("\n"));
      }
      cleanup();
    }

    function next() {
      if (stopped) {
        return;
      }
      if (index >= items.length) {
        finish(false);
        return;
      }
      var item = items[index];
      var xhr = new XMLHttpRequest();
      currentXhr = xhr;
      xhr.open("POST", "/upload");
      xhr.setRequestHeader("X-CSRF-Token", csrf);
      xhr.responseType = "json";
      xhr.upload.onprogress = function (event) {
        if (stopped) { return; }
        tick(event.lengthComputable ? event.loaded : 0, item);
      };
      xhr.onload = function () {
        currentXhr = null;
        if (stopped) { return; }
        var payload = xhr.response || {};
        if (xhr.status === 200 && payload.saved && payload.saved.length > 0) {
          okCount++;
        } else {
          var errors = payload.errors || [];
          failures = failures.concat(errors.length > 0 ? errors : [item.file.name + "：上传失败（HTTP " + xhr.status + "）"]);
        }
        doneBytes += item.file.size;
        index++;
        next();
      };
      xhr.onerror = function () {
        currentXhr = null;
        if (stopped) { return; }
        failures.push(item.file.name + "：网络异常，上传未完成");
        doneBytes += item.file.size;
        index++;
        next();
      };
      xhr.onabort = function () {
        currentXhr = null;
        if (stopped) { return; }
        failures.push(item.file.name + "：上传被中止");
        doneBytes += item.file.size;
        index++;
        next();
      };
      var form = new FormData();
      form.append("relpath", item.rel);
      form.append("file", item.file, item.file.name);
      xhr.send(form);
    }

    next();
  }

  load("");
  loadTree();
})();
