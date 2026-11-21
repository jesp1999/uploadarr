(function () {
  var form = document.getElementById("upload-form");
  var input = document.getElementById("files");
  var results = document.getElementById("results");
  var max = Number(form.dataset.max);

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

  function send(file) {
    return new Promise(function (resolve) {
      var r = row(file.name);
      if (/\.zip$/i.test(file.name) && form.dataset.zip !== "1") {
        r.status.textContent = "refused: zip uploads are limited to trusted accounts";
        r.li.className = "error";
        return resolve();
      }
      if (file.size > max) {
        r.status.textContent = "too large";
        r.li.className = "error";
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
        try { body = JSON.parse(xhr.responseText); } catch (e) { /* not JSON */ }
        if (xhr.status === 201) {
          r.status.textContent = "accepted, waiting for review";
        } else {
          r.status.textContent = "refused: " + (body.error || "error " + xhr.status);
          r.li.className = "error";
        }
        resolve();
      };
      xhr.onerror = function () {
        r.status.textContent = "refused: the connection failed";
        r.li.className = "error";
        resolve();
      };
      r.status.textContent = "uploading 0%";
      xhr.send(file);
    });
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    var files = Array.prototype.slice.call(input.files);
    input.value = "";
    files.reduce(function (chain, file) { return chain.then(function () { return send(file); }); }, Promise.resolve());
  });
})();
