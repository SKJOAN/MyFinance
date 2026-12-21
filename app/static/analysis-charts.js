// Interaktive grafer for Analyse og Budsjett: tooltip ved hover, klikk for å se
// transaksjonene bak tallet, og klikk i forklaringen for å skjule en serie.
(function () {
  const css = getComputedStyle(document.documentElement);
  const v = (name) => css.getPropertyValue(name).trim();
  const nok = new Intl.NumberFormat("nb-NO", { maximumFractionDigits: 0 });
  const kr = (x) => `${nok.format(x)} kr`;
  const monthName = (ym) => {
    const [y, m] = ym.split("-").map(Number);
    return new Date(y, m - 1, 1).toLocaleDateString("nb-NO", { month: "short", year: "numeric" });
  };
  const monthRange = (ym) => {
    const [y, m] = ym.split("-").map(Number);
    const last = new Date(y, m, 0).getDate();
    return `fra=${ym}-01&til=${ym}-${String(last).padStart(2, "0")}`;
  };
  const catParam = (id) => (id === null || id === undefined ? "" : `&kategori=${id}`);
  const go = (url) => { window.location.href = url; };
  const json = (id) => { const el = document.getElementById(id); return el ? JSON.parse(el.textContent) : null; };
  // Kategorifarger i fast rekkefølge. «Andre» er alltid nøytral grå.
  const slots = [1, 2, 3, 4, 5, 6, 7, 8].map((i) => v(`--series-${i}`));
  const otherColor = v("--series-other");
  const noneColor = v("--series-none");

  Chart.defaults.font.family = v("--font") || "system-ui, sans-serif";
  Chart.defaults.color = v("--muted");
  const tooltip = {
    backgroundColor: "#ffffff", titleColor: v("--fg"), bodyColor: v("--fg"), footerColor: v("--muted"),
    borderColor: v("--line"), borderWidth: 1, padding: 10, boxPadding: 4, usePointStyle: true,
  };
  const pointer = (evt, els) => { evt.native.target.style.cursor = els.length ? "pointer" : "default"; };
  const moneyAxis = (stacked) => ({
    stacked, beginAtZero: true, grid: { color: v("--grid") }, border: { display: false },
    ticks: { callback: (val) => kr(val), maxTicksLimit: 6 },
  });

  // Forbruk per kategori per måned (stablet)
  const monthly = json("cat-month-data");
  const monthEl = document.getElementById("catMonthChart");
  if (monthly && monthEl && monthly.months.length) {
    let slot = 0;
    const datasets = monthly.series.map((s) => ({
      label: s.name, data: s.values, catId: s.id, other: s.other,
      backgroundColor: s.id === null ? otherColor : s.id === "ingen" ? noneColor : slots[slot++],
      borderColor: "#ffffff", borderWidth: { top: 2 }, borderSkipped: false, maxBarThickness: 36,
    }));
    new Chart(monthEl, {
      type: "bar",
      data: { labels: monthly.months.map(monthName), datasets },
      options: {
        responsive: true, maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        onHover: pointer,
        onClick: (evt, els, chart) => {
          const hit = chart.getElementsAtEventForMode(evt, "nearest", { intersect: true }, false)[0];
          const index = hit ? hit.index : (els[0] && els[0].index);
          if (index === undefined) return;
          const ds = hit ? chart.data.datasets[hit.datasetIndex] : null;
          go(`/transaksjoner?overforinger=skjul&${monthRange(monthly.months[index])}${ds ? catParam(ds.catId) : ""}`);
        },
        plugins: {
          legend: { position: "bottom", labels: { usePointStyle: true, pointStyle: "rectRounded", boxWidth: 10, padding: 14, color: v("--fg") } },
          tooltip: {
            ...tooltip,
            itemSort: (a, b) => b.parsed.y - a.parsed.y,
            filter: (item) => item.parsed.y > 0,
            callbacks: {
              label: (ctx) => ` ${ctx.dataset.label}: ${kr(ctx.parsed.y)}`,
              footer: (items) => {
                const i = items[0].dataIndex;
                const total = items[0].chart.data.datasets.reduce((sum, ds, di) =>
                  sum + (items[0].chart.isDatasetVisible(di) ? ds.data[i] : 0), 0);
                const lines = [`Sum utgifter: ${kr(total)}`, `Inntekt: ${kr(monthly.income[i])}`];
                const other = monthly.series.find((s) => s.id === null);
                if (other) lines.push(`Andre: ${other.other.slice(0, 5).join(", ")}${other.other.length > 5 ? " …" : ""}`);
                lines.push("Klikk på en del for transaksjonene");
                return lines;
              },
            },
          },
        },
        scales: { x: { stacked: true, grid: { display: false }, border: { color: v("--axis") } }, y: moneyAxis(true) },
      },
    });
  }

  // Snitt per måned per kategori (liggende stolper, én serie)
  const cats = json("cat-data");
  const catEl = document.getElementById("catChart");
  if (cats && catEl && cats.rows.length) {
    const rows = cats.rows;
    new Chart(catEl, {
      type: "bar",
      data: {
        labels: rows.map((r) => r.name),
        datasets: [{ label: "Snitt per måned", data: rows.map((r) => r.monthly), backgroundColor: v("--series-1"),
          hoverBackgroundColor: v("--series-1-hover"), borderRadius: 4, borderSkipped: "start", maxBarThickness: 20 }],
      },
      options: {
        indexAxis: "y", responsive: true, maintainAspectRatio: false,
        onHover: pointer,
        onClick: (evt, els) => {
          if (!els.length) return;
          const r = rows[els[0].index];
          go(`/transaksjoner?overforinger=skjul&fra=${cats.fra}&til=${cats.til}${catParam(r.id)}`);
        },
        plugins: {
          legend: { display: false },
          tooltip: {
            ...tooltip,
            callbacks: {
              label: (ctx) => ` Snitt: ${kr(ctx.parsed.x)} per måned`,
              afterLabel: (ctx) => {
                const r = rows[ctx.dataIndex];
                const lines = [` Siste 3 måneder: ${kr(r.recent)} per måned`];
                if (r.change !== null) lines.push(` Endring: ${r.change > 0 ? "+" : ""}${Math.round(r.change * 100)} %`);
                return lines;
              },
              footer: () => "Klikk for transaksjonene",
            },
          },
        },
        scales: {
          x: { ...moneyAxis(false), position: "top" },
          y: { grid: { display: false }, border: { color: v("--axis") }, ticks: { color: v("--fg") } },
        },
      },
    });
  }

  // Budsjett mot forbruk denne måneden
  const budget = json("budget-data");
  const budgetEl = document.getElementById("budgetChart");
  if (budget && budgetEl && budget.rows.length) {
    const rows = budget.rows;
    const bar = { borderRadius: 4, borderSkipped: "start", maxBarThickness: 14 };
    new Chart(budgetEl, {
      type: "bar",
      data: {
        labels: rows.map((r) => r.name),
        datasets: [
          { label: "Budsjett", data: rows.map((r) => r.budget), backgroundColor: v("--series-1"), hoverBackgroundColor: v("--series-1-hover"), ...bar },
          { label: "Brukt", data: rows.map((r) => r.spent), backgroundColor: v("--series-2"), hoverBackgroundColor: v("--series-2-hover"), ...bar },
        ],
      },
      options: {
        indexAxis: "y", responsive: true, maintainAspectRatio: false,
        datasets: { bar: { categoryPercentage: 0.75, barPercentage: 0.9 } },
        interaction: { mode: "index", intersect: false, axis: "y" },
        onHover: pointer,
        onClick: (evt, els) => {
          if (!els.length) return;
          go(`/transaksjoner?overforinger=skjul&${monthRange(budget.month)}${catParam(rows[els[0].index].id)}`);
        },
        plugins: {
          legend: { display: false },
          tooltip: {
            ...tooltip,
            callbacks: {
              label: (ctx) => ` ${ctx.dataset.label}: ${kr(ctx.parsed.x)}`,
              footer: (items) => {
                const r = rows[items[0].dataIndex];
                const left = r.budget - r.spent;
                return [left >= 0 ? `Igjen: ${kr(left)}` : `Over budsjett: ${kr(-left)}`, "Klikk for transaksjonene"];
              },
            },
          },
        },
        scales: {
          x: { ...moneyAxis(false), position: "top" },
          y: { grid: { display: false }, border: { color: v("--axis") }, ticks: { color: v("--fg") } },
        },
      },
    });
  }
})();
