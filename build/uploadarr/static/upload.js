(function () {
  var form = document.getElementById("upload-form");
  var input = document.getElementById("files");
  var results = document.getElementById("results");
  var max = Number(form.dataset.max);
  var say = window.UploadarrMessages;

  function row(name) {
    var li = document.createElement("li");
    var label = document.createElement("span");
    label.textContent = name + " — ";
    var status = document.createElement("span");
    status.textContent = "waiting";
    li.appendChild(label);
    li.appendChild(status);
    results.appendChild(li);
    return { li: li, status: status };
  }

  // Problems never block an upload; they are what the uploader may want to fix before an admin files it.
  function showProblems(r, problems) {
    if (!problems.length) return;
    var intro = document.createElement("div");
    intro.textContent = "Accepted, but you may want to fix:";
    var list = document.createElement("ul");
    list.className = "problems";
    problems.forEach(function (p) {
      var li = document.createElement("li");
      li.className = p.severity;
      li.textContent = p.message;
      list.appendChild(li);
    });
    r.li.appendChild(intro);
    r.li.appendChild(list);
  }

  function fail(r, prefix, reason) {
    r.status.textContent = prefix + ": " + reason;
    r.li.className = "error";
  }

  // Ask the app a cheap question first. A signed-out browser is redirected to the login portal, which fetch
  // reports as an opaque redirect, so an expired sign-in is caught before a large file is sent.
  function checkSession() {
    return fetch(form.dataset.sessionUrl, { credentials: "same-origin", redirect: "manual", cache: "no-store" })
      .then(function (res) {
        if (res.type === "opaqueredirect" || res.status === 401) return "expired";
        if (res.status === 403) return "forbidden";
        if (res.status >= 500) return "server";
        return res.ok ? "ok" : "unreachable";
      })
      .catch(function () { return "unreachable"; });
  }

  function send(file) {
    return new Promise(function (resolve) {
      var r = row(file.name);
      if (/\.zip$/i.test(file.name) && form.dataset.zip !== "1") {
        fail(r, "refused", "zip uploads are limited to trusted accounts");
        return resolve();
      }
      if (file.size > max) {
        fail(r, "refused", "the file is larger than the server's limit");
        return resolve();
      }
      r.status.textContent = "checking your sign-in";
      checkSession().then(function (state) {
        if (state !== "ok") {
          fail(r, "not sent", say.explainSession(state));
          return resolve();
        }
        var xhr = new XMLHttpRequest();
        xhr.open("POST", form.dataset.url + "?name=" + encodeURIComponent(file.name));
        xhr.setRequestHeader("Content-Type", "application/octet-stream");
        xhr.upload.onprogress = function (e) {
          if (e.lengthComputable) r.status.textContent = "uploading " + Math.round(100 * e.loaded / e.total) + "%";
        };
        xhr.onload = function () {
          var body = {};
          try { body = JSON.parse(xhr.responseText); } catch (e) { /* not JSON: a proxy or login page answered */ }
          if (xhr.status === 201 && body.ok) {
            r.status.textContent = "accepted, waiting for review";
            showProblems(r, body.problems || []);
          } else {
            fail(r, "refused", say.explainStatus(xhr.status, body));
          }
          resolve();
        };
        xhr.onerror = function () {
          // The connection died. Ask again why, so a session that expired mid-upload is named as such.
          checkSession().then(function (after) {
            fail(r, "failed", after === "ok" || after === "unreachable" ? say.explainStatus(0, null)
                                                                         : say.explainSession(after));
            resolve();
          });
        };
        r.status.textContent = "uploading 0%";
        xhr.send(file);
      });
    });
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    var files = Array.prototype.slice.call(input.files);
    input.value = "";
    files.reduce(function (chain, file) { return chain.then(function () { return send(file); }); }, Promise.resolve());
  });
})();
