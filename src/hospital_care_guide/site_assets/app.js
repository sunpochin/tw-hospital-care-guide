(function () {
  "use strict";

  var VERDICT_LABELS = {
    verified: "已獨立驗證",
    unverifiable: "無法驗證",
    needs_correction: "待修正",
    pending: "待收錄"
  };

  var MODEL_LABELS = {
    one_on_one: "一對一自聘",
    shared_integrated: "住院整合共照",
    both: "一對一＋共聘",
    unknown: "未載明",
    pending: "待收錄"
  };

  var MEAL_LABELS = {
    included: "含餐費",
    separate: "另計",
    unknown: "未載明"
  };

  var ENTITY_TYPE_LABELS = {
    company: "公司法人（company）",
    business: "獨資／合夥行號（business）",
    cooperative: "勞動合作社（cooperative）",
    other: "其他法人／單位（other）"
  };

  var WDA_LABELS = {
    licensed_matched: {
      title: "命中評鑑名冊",
      desc: "統一編號或名稱命中私立就服機構評鑑資料。"
    },
    unmatched_non_broker: {
      title: "非外勞仲介對象（未納入）",
      desc: "勞動合作社、企業社、醫院或非營利法人，本就不屬於外勞仲介評鑑範圍。"
    },
    unmatched_company: {
      title: "一般公司未命中",
      desc: "登記為公司法人，但本次尚未載入外部評鑑 CSV 或不在外勞仲介名單中。"
    }
  };

  var state = {
    data: null
  };

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function safeExternalUrl(url) {
    if (!url || typeof url !== "string") {
      return null;
    }
    try {
      var parsed = new URL(url);
      if (parsed.protocol === "https:" || parsed.protocol === "http:") {
        return parsed.href;
      }
    } catch (_err) {
      return null;
    }
    return null;
  }

  function formatNtd(amount) {
    if (amount === null || amount === undefined || Number.isNaN(Number(amount))) {
      return "—";
    }
    return "NT$ " + Number(amount).toLocaleString("zh-TW");
  }

  function formatCnyRule(cny) {
    if (!cny || cny.rule_type === "not_specified") {
      return "未載明";
    }
    if (cny.rule_type === "multiplier" && cny.multiplier) {
      var desc = cny.days_description ? cny.days_description + " " : "";
      return desc + "×" + cny.multiplier;
    }
    if (cny.rule_type === "flat_add" && cny.flat_add_ntd) {
      return "+" + Number(cny.flat_add_ntd).toLocaleString("zh-TW") + " 元";
    }
    return cny.raw_text || cny.rule_type;
  }

  function renderKpis(data) {
    var kpis = data.kpis;
    document.getElementById("kpi-coverage").textContent =
      kpis.covered_hospitals + " / " + kpis.total_target_hospitals;
    document.getElementById("kpi-verified").textContent = String(kpis.verified_hospitals);
    document.getElementById("kpi-clusters").textContent = String(kpis.track_b_clusters);
    var billions = kpis.track_b_total_award_ntd / 100000000;
    document.getElementById("kpi-award-total").textContent =
      "NT$ " + (billions >= 1 ? billions.toFixed(2) + " 億" : Number(kpis.track_b_total_award_ntd).toLocaleString("zh-TW"));
    document.getElementById("footer-updated").textContent =
      "資料更新日期：" + data.generated_at;
  }

  function populateCountyFilter(hospitals) {
    var select = document.getElementById("county-filter");
    var seen = {};
    var counties = [];
    hospitals.forEach(function (h) {
      if (!seen[h.county]) {
        seen[h.county] = true;
        counties.push(h.county);
      }
    });
    counties.sort().forEach(function (county) {
      var opt = document.createElement("option");
      opt.value = county;
      opt.textContent = county;
      select.appendChild(opt);
    });
  }

  function buildEvidenceDrawer(h) {
    var details = el("details", "evidence-drawer");
    details.appendChild(el("summary", "", "展開獨立驗證摘要與逐字證據（" + h.evidence.length + " 則）"));
    var body = el("div", "drawer-body");

    if (h.verification && h.verification.summary) {
      body.appendChild(el("p", "", "驗證結論：" + h.verification.summary));
    }

    var issues = (h.verification && h.verification.issues) || [];
    var warnings = (h.verification && h.verification.deterministic_warnings) || [];
    if (issues.length > 0 || warnings.length > 0) {
      var box = el("div", "warning-box");
      box.appendChild(el("strong", "", "驗證與檢核提醒"));
      var ul = document.createElement("ul");
      issues.forEach(function (issue) {
        var parts = ["[" + (issue.severity || "info") + "] " + (issue.field || "unknown")];
        if (issue.observed_value !== null && issue.observed_value !== undefined && issue.observed_value !== "") {
          parts.push("原文：" + issue.observed_value);
        }
        if (issue.reason) {
          parts.push(issue.reason);
        }
        ul.appendChild(el("li", "", parts.join(" — ")));
      });
      warnings.forEach(function (w) {
        ul.appendChild(el("li", "", w));
      });
      box.appendChild(ul);
      body.appendChild(box);
    }

    h.evidence.forEach(function (ev) {
      var qCard = el("div", "quote-card");
      qCard.appendChild(el("blockquote", "", ev.verbatim_quote));
      var meta = el("div", "quote-meta");
      meta.appendChild(el("span", "", ev.artifact_type.toUpperCase() + (ev.page_number ? " 第 " + ev.page_number + " 頁" : "")));
      if (ev.artifact_sha256) {
        meta.appendChild(el("span", "", "SHA-256：" + ev.artifact_sha256.slice(0, 12)));
      }
      var safeHref = safeExternalUrl(ev.source_url);
      if (safeHref) {
        var link = el("a", "", "官方來源");
        link.href = safeHref;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        meta.appendChild(link);
      }
      qCard.appendChild(meta);
      body.appendChild(qCard);
    });

    details.appendChild(body);
    return details;
  }

  function renderHospitals() {
    if (!state.data) {
      return;
    }
    var search = document.getElementById("hospital-search").value.trim().toLowerCase();
    var county = document.getElementById("county-filter").value;
    var model = document.getElementById("model-filter").value;
    var verdict = document.getElementById("verdict-filter").value;

    var filtered = state.data.hospitals.filter(function (h) {
      if (county !== "all" && h.county !== county) {
        return false;
      }
      if (verdict !== "all" && h.verdict !== verdict) {
        return false;
      }
      if (model === "one_on_one_or_both" && h.service_model !== "one_on_one" && h.service_model !== "both") {
        return false;
      }
      if (model === "shared_integrated" && h.service_model !== "shared_integrated") {
        return false;
      }
      if (model === "pending" && h.status !== "pending") {
        return false;
      }
      if (search) {
        var haystack = [h.name, h.county, h.level, h.notes || "", h.official_domain].join(" ").toLowerCase();
        if (haystack.indexOf(search) === -1) {
          return false;
        }
      }
      return true;
    });

    document.getElementById("hospital-count").textContent =
      "顯示 " + filtered.length + " / " + state.data.hospitals.length + " 家醫院";

    var list = document.getElementById("hospital-list");
    list.textContent = "";

    if (filtered.length === 0) {
      list.appendChild(el("div", "empty-state", "沒有符合篩選條件的醫院資料，請調整搜尋或條件。"));
      return;
    }

    filtered.forEach(function (h) {
      var card = el("article", "hospital-card" + (h.status === "pending" ? " pending" : ""));

      var head = el("div", "card-head");
      var titleWrap = document.createElement("div");
      titleWrap.appendChild(el("h3", "hospital-name", h.name));
      titleWrap.appendChild(el("div", "hospital-meta", h.county + "・" + h.level + "・" + h.official_domain));
      head.appendChild(titleWrap);
      head.appendChild(el("span", "badge badge-" + h.verdict, VERDICT_LABELS[h.verdict] || h.verdict));
      card.appendChild(head);

      var metrics = el("div", "fee-metrics");
      var feeItems = [
        ["12 小時班", h.fee_12h_ntd !== null ? formatNtd(h.fee_12h_ntd) : "—"],
        ["24 小時全班", h.fee_24h_ntd !== null ? formatNtd(h.fee_24h_ntd) : "—"],
        ["春節加價", formatCnyRule(h.cny_surcharge)]
      ];
      feeItems.forEach(function (pair) {
        var item = el("div", "metric-item");
        item.appendChild(el("div", "metric-label", pair[0]));
        item.appendChild(el("div", "metric-val", pair[1]));
        metrics.appendChild(item);
      });
      card.appendChild(metrics);

      var tags = el("div", "card-tags");
      tags.appendChild(el("span", "tag", "模式：" + (MODEL_LABELS[h.service_model] || h.service_model)));
      tags.appendChild(el("span", "tag", "伙食費：" + (MEAL_LABELS[h.meal_fee_policy] || h.meal_fee_policy) + (h.meal_fee_ntd ? " " + h.meal_fee_ntd + " 元" : "")));
      if (h.effective_date) {
        tags.appendChild(el("span", "tag", "生效／公告日：" + h.effective_date));
      }
      if (h.cross_track_vendors && h.cross_track_vendors.length > 0) {
        var names = h.cross_track_vendors.map(function (v) {
          return v.tender_name;
        }).join("、");
        tags.appendChild(el("span", "tag tag-cross", "標案交叉印證：" + names));
      }
      card.appendChild(tags);

      if (h.notes) {
        card.appendChild(el("p", "card-notes", h.notes));
      }

      if (h.status === "covered") {
        card.appendChild(buildEvidenceDrawer(h));
      }

      // 依後端預先過濾與 URL 編碼的公開回報連結建立外部按鈕，避免前端拼裝造成個資或 XSS 風險。
      var feedbackHref = safeExternalUrl(h.feedback_url);
      if (feedbackHref) {
        var actions = el("div", "card-actions");
        var feedbackLink = el("a", "feedback-link", "回報更新／更正（GitHub）");
        feedbackLink.href = feedbackHref;
        feedbackLink.target = "_blank";
        feedbackLink.rel = "noopener noreferrer";
        feedbackLink.setAttribute(
          "aria-label",
          "回報或更正 " + h.name + " 收費標準（於新分頁開啟 GitHub）"
        );
        actions.appendChild(feedbackLink);
        card.appendChild(actions);
      }

      list.appendChild(card);
    });
  }

  function renderTrackB(trackB) {
    var bars = document.getElementById("entity-type-bars");
    bars.textContent = "";
    var total = trackB.cluster_count || 1;
    ["company", "business", "cooperative", "other"].forEach(function (key) {
      var count = (trackB.entity_types && trackB.entity_types[key]) || 0;
      var pct = Math.round((count / total) * 1000) / 10;
      var row = el("div", "bar-row");
      var labelRow = el("div", "bar-label-row");
      labelRow.appendChild(el("span", "", ENTITY_TYPE_LABELS[key]));
      labelRow.appendChild(el("strong", "", count + " 群組（" + pct + "%）"));
      var track = el("div", "bar-track");
      var fill = el("div", "bar-fill");
      fill.style.width = Math.max(pct, count > 0 ? 2 : 0) + "%";
      track.appendChild(fill);
      row.appendChild(labelRow);
      row.appendChild(track);
      bars.appendChild(row);
    });

    var wdaList = document.getElementById("wda-status-list");
    wdaList.textContent = "";
    ["licensed_matched", "unmatched_non_broker", "unmatched_company"].forEach(function (key) {
      var count = (trackB.wda_statuses && trackB.wda_statuses[key]) || 0;
      var meta = WDA_LABELS[key];
      var item = el("div", "stat-item");
      var head = el("div", "stat-item-head");
      head.appendChild(el("span", "", meta.title));
      head.appendChild(el("span", "", count + " 群組"));
      item.appendChild(head);
      item.appendChild(el("div", "stat-item-desc", meta.desc));
      wdaList.appendChild(item);
    });

    var cross = document.getElementById("cross-track-list");
    cross.textContent = "";
    (trackB.cross_track_highlights || []).forEach(function (block) {
      var wrap = el("div", "cross-track-item");
      wrap.appendChild(el("strong", "", block.hospital_name + " — " + block.source_label));
      var ul = document.createElement("ul");
      block.vendors.forEach(function (v) {
        ul.appendChild(el("li", "", v.pdf_name + " ↔ " + v.tender_name + "：" + v.note));
      });
      wrap.appendChild(ul);
      cross.appendChild(wrap);
    });

    if (trackB.enriched_registry_count) {
      cross.appendChild(
        el("p", "muted", "目前已補齊商工／合作社登記資料：" + trackB.enriched_registry_count + " 筆。")
      );
    }

    var reviewCandidates = trackB.manual_review_candidates || [];
    if (reviewCandidates.length > 0) {
      var reviewWrap = el("div", "cross-track-item");
      reviewWrap.appendChild(el("strong", "", "高價值人工複核候選群組"));
      var rUl = document.createElement("ul");
      reviewCandidates.forEach(function (item) {
        rUl.appendChild(el("li", "", item.group + "（" + item.status + "）：" + item.detail));
      });
      reviewWrap.appendChild(rUl);
      cross.appendChild(reviewWrap);
    }

    renderVendorRows(trackB.top_vendors || []);
  }

  function renderVendorRows(vendors) {
    var query = document.getElementById("vendor-search").value.trim().toLowerCase();
    var tbody = document.getElementById("vendor-tbody");
    tbody.textContent = "";

    var filtered = vendors.filter(function (v) {
      if (!query) {
        return true;
      }
      return [v.name, v.entity_type, v.tax_id, v.wda_status].join(" ").toLowerCase().indexOf(query) !== -1;
    });

    if (filtered.length === 0) {
      var trEmpty = document.createElement("tr");
      var tdEmpty = el("td", "", "沒有符合條件的廠商。");
      tdEmpty.colSpan = 6;
      trEmpty.appendChild(tdEmpty);
      tbody.appendChild(trEmpty);
      return;
    }

    filtered.forEach(function (v) {
      var tr = document.createElement("tr");
      tr.appendChild(el("td", "", v.name));
      tr.appendChild(el("td", "", v.entity_type));
      tr.appendChild(el("td", "", v.tax_id));
      tr.appendChild(el("td", "num", String(v.tender_count)));
      tr.appendChild(el("td", "num", Number(v.total_award_amount_ntd).toLocaleString("zh-TW")));
      var statusLabel = WDA_LABELS[v.wda_status] ? WDA_LABELS[v.wda_status].title : v.wda_status;
      tr.appendChild(el("td", "", statusLabel));
      tbody.appendChild(tr);
    });
  }

  function setupTabs() {
    var tabs = Array.prototype.slice.call(document.querySelectorAll('[role="tab"]'));
    function activate(tab) {
      tabs.forEach(function (t) {
        var selected = t === tab;
        t.classList.toggle("active", selected);
        t.setAttribute("aria-selected", selected ? "true" : "false");
        t.setAttribute("tabindex", selected ? "0" : "-1");
        var panel = document.getElementById(t.getAttribute("aria-controls"));
        if (panel) {
          panel.hidden = !selected;
        }
      });
    }

    tabs.forEach(function (tab, idx) {
      tab.addEventListener("click", function () {
        activate(tab);
      });
      tab.addEventListener("keydown", function (e) {
        var nextIdx = idx;
        if (e.key === "ArrowRight") {
          nextIdx = (idx + 1) % tabs.length;
        } else if (e.key === "ArrowLeft") {
          nextIdx = (idx - 1 + tabs.length) % tabs.length;
        } else {
          return;
        }
        e.preventDefault();
        tabs[nextIdx].focus();
        activate(tabs[nextIdx]);
      });
    });
  }

  function init() {
    setupTabs();
    ["hospital-search", "county-filter", "model-filter", "verdict-filter"].forEach(function (id) {
      var ctrl = document.getElementById(id);
      ctrl.addEventListener(id === "hospital-search" ? "input" : "change", renderHospitals);
    });
    document.getElementById("vendor-search").addEventListener("input", function () {
      if (state.data) {
        renderVendorRows(state.data.track_b.top_vendors || []);
      }
    });

    fetch("./data/site_data.json")
      .then(function (resp) {
        if (!resp.ok) {
          throw new Error("HTTP " + resp.status);
        }
        return resp.json();
      })
      .then(function (data) {
        state.data = data;
        renderKpis(data);
        populateCountyFilter(data.hospitals);
        renderHospitals();
        renderTrackB(data.track_b);
      })
      .catch(function (err) {
        document.getElementById("hospital-count").textContent = "載入資料失敗：" + err.message;
      });
  }

  init();
})();
