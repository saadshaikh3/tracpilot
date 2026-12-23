const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

function draw(canvas) {
  const data = JSON.parse(canvas.dataset.values);
  const weekly = canvas.dataset.chart === "weeks";
  const series = css("--series");
  return new Chart(canvas, {
    type: weekly ? "bar" : "line",
    data: { labels: data.labels, datasets: [{
      data: data.values, backgroundColor: series, borderColor: series, maxBarThickness: 24,
      borderRadius: { topLeft: 4, topRight: 4 }, borderWidth: weekly ? 0 : 2,
      pointRadius: 4, pointHoverRadius: 6, pointBorderColor: css("--surface"), pointBorderWidth: 2,
    }] },
    options: {
      maintainAspectRatio: false, animation: false,
      interaction: { mode: "index", intersect: false },
      plugins: { legend: { display: false }, tooltip: { displayColors: false, callbacks: {
        title: (items) => (weekly ? `Week of ${items[0].label}` : items[0].label),
        label: (item) => weekly ? `${item.raw} sent` : `${item.raw}% of ${data.sizes[item.dataIndex]}`,
      } } },
      scales: {
        x: { grid: { display: false }, border: { color: css("--line") },
          ticks: { color: css("--soft"), maxRotation: 0, autoSkipPadding: 16 } },
        y: { beginAtZero: true, suggestedMax: weekly ? 4 : 100, border: { display: false },
          grid: { color: css("--line") },
          ticks: { color: css("--soft"), precision: 0, stepSize: weekly ? undefined : 25, callback: (v) => (weekly ? v : `${v}%`) } },
      },
    },
  });
}

let charts = [];
const redraw = () => {
  charts.forEach((chart) => chart.destroy());
  charts = [...document.querySelectorAll("canvas[data-chart]")].map(draw);
};
redraw();
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", redraw);
