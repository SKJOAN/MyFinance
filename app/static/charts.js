// Interaktive grafer. Alle grafer i appen skal ha tooltip ved hover og
// klikk for å bore ned til transaksjonene bak tallene.
(function () {
  const css = getComputedStyle(document.documentElement);
  const v = (name) => css.getPropertyValue(name).trim();
  const nok = new Intl.NumberFormat("nb-NO", { maximumFractionDigits: 0 });
  const nok2 = new Intl.NumberFormat("nb-NO", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const monthName = (ym) => {
    const [y, m] = ym.split("-").map(Number);
    return new Date(y, m - 1, 1).toLocaleDateString("nb-NO", { month: "short", year: "numeric" });
  };
  const monthRange = (ym) => {
    const [y, m] = ym.split("-").map(Number);
    const last = new Date(y, m, 0).getDate();
    return `fra=${ym}-01&til=${ym}-${String(last).padStart(2, "0")}`;
  };

  Chart.defaults.font.family = v("--font") || "system-ui, sans-serif";
  Chart.defaults.color = v("--muted");

  const el = document.getElementById("monthChart");
  const dataEl = document.getElementById("chart-data");
  if (!el || !dataEl) return;
  const data = JSON.parse(dataEl.textContent);

  const bar = { borderRadius: 4, borderSkipped: "start", borderWidth: 0, maxBarThickness: 28 };
  new Chart(el, {
    type: "bar",
    data: {
      labels: data.map((d) => monthName(d.month)),
      datasets: [
        { label: "Inn", data: data.map((d) => d.inn), backgroundColor: v("--series-1"), hoverBackgroundColor: v("--series-1-hover"), ...bar },
        { label: "Ut", data: data.map((d) => d.ut), backgroundColor: v("--series-2"), hoverBackgroundColor: v("--series-2-hover"), ...bar },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      datasets: { bar: { categoryPercentage: 0.7, barPercentage: 0.9 } },
      interaction: { mode: "index", intersect: false },
      onHover: (evt, els) => { evt.native.target.style.cursor = els.length ? "pointer" : "default"; },
      onClick: (evt, els) => {
        if (!els.length) return;
        window.location.href = "/transaksjoner?overforinger=skjul&" + monthRange(data[els[0].index].month);
      },
      plugins: {
        legend: { display: false },
        tooltip: {
          backgroundColor: "#ffffff",
          titleColor: v("--fg"),
          bodyColor: v("--fg"),
          footerColor: v("--muted"),
          borderColor: v("--line"),
          borderWidth: 1,
          padding: 10,
          boxPadding: 4,
          usePointStyle: true,
          callbacks: {
            label: (ctx) => ` ${ctx.dataset.label}: ${nok2.format(ctx.parsed.y)} kr`,
            footer: (items) => {
              const d = data[items[0].dataIndex];
              const net = d.inn - d.ut;
              const lines = [`Netto: ${net >= 0 ? "+" : ""}${nok2.format(net)} kr`];
              if (d.overfort) lines.push(`Flyttet mellom egne kontoer: ${nok2.format(d.overfort)} kr (ikke med)`);
              lines.push(`${d.antall} transaksjoner · klikk for detaljer`);
              return lines;
            },
          },
        },
      },
      scales: {
        x: { grid: { display: false }, border: { color: v("--axis") } },
        y: {
          beginAtZero: true,
          grid: { color: v("--grid") },
          border: { display: false },
          ticks: { callback: (val) => nok.format(val) + " kr", maxTicksLimit: 6 },
        },
      },
    },
  });
})();
