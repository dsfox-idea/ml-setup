// Lays out docs/pipeline.html with ELK Layered and writes the result into the page's "layout" block.
//
//   cd docs/tools && npm ci && node build_layout.mjs
//
// Every view (each stage, the whole path) is laid out once; the hook checks of each step with hooks are laid out on
// their own, for the card the page opens from the step's H, so opening them never moves the map. Lanes are the actors
// (person, agent, hooks and commands); a node keeps to its lane. The build fails, naming each violation, when an arrow
// crosses a node or another arrow, makes a detour or bends more than four times, a node leaves its lane, a label
// covers a node or another label, or the main path goes up. tests/test_pipeline_page.py checks that the layout belongs
// to the page's current model (its sha256).
import ELK from "elkjs/lib/elk.bundled.js";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const PAGE = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "pipeline.html");
const MODEL_BLOCK = /(<script type="application\/json" id="model">)([\s\S]*?)(<\/script>)/;
const LAYOUT_BLOCK = /(<script type="application\/json" id="layout">)([\s\S]*?)(<\/script>)/;

const LANES = ["human", "agent", "tools", "checks"];  // checks: the one lane of a hook chain, laid out on its own
const LANE_WIDTH = 700;  // room for ELK to route; compact() narrows what stays empty
const SIZE = {
  box: [200, 72], fork: [236, 90], portal: [200, 40], pill: [200, 40], check: [236, 96], outcome: [220, 72],
};
// Interactive placement keeps each node at its lane's preset position as far as the layout allows.
const PLACEMENT = {"elk.layered.crossingMinimization.semiInteractive": "true", "elk.layered.nodePlacement.strategy": "INTERACTIVE"};
const ARROW_LEG = 16;  // px straight before an arrowhead, as the page draws it (pipeline.html curve())
const MAIN_LABELS = new Set(["да", "yes", "утверждаю", "approve"]);

const page = fs.readFileSync(PAGE, "utf8");
const modelText = page.match(MODEL_BLOCK)[2];
const model = JSON.parse(modelText);
const nodeById = Object.fromEntries(model.nodes.map(node => [node.id, node]));
const stageIndex = Object.fromEntries(model.stages.map((stage, index) => [stage.id, index]));

const byIdIn = id => Boolean(nodeById[id]);
const overlaps = (a, b) => a[0] < b[0] + b[2] && b[0] < a[0] + a[2] && a[1] < b[1] + b[3] && b[1] < a[1] + a[3];
const labelWidth = text => Math.round(text.length * 6.4 + 12);

// The nodes and edges of one view: a stage (with links to the stages around it) or the whole path.
function viewGraph(view, loops = {}) {
  const inside = node => view === "all" || node.stage === view;
  const nodes = model.nodes.filter(inside).map(node => ({id: node.id, lane: node.lane, shape: node.shape === "fork" ? "fork" : "box",
                                                        stage: node.stage, order: model.nodes.indexOf(node)}));
  const edges = [];
  const extra = [];
  model.edges.forEach(([from, to, label, back, hint], index) => {
    const a = nodeById[from], b = nodeById[to];
    // On the whole path a way back to another stage, or a jump over a stage, is a connector at its source (ISO 5807).
    // a way back over more than three steps is a connector too, in any view: its loop would cross the path
    const longBack = back && (model.nodes.indexOf(a) - model.nodes.indexOf(b) > 3 || loops[`${from}->${to}`] === "connector");
    const far = longBack || view === "all" && a.stage !== b.stage
      && (back || Math.abs(stageIndex[b.stage] - stageIndex[a.stage]) > 1 || hint?.whole === "connector" || loops[`${from}->${to}`] === "connector");
    if (inside(a) && inside(b) && !far) {
      edges.push({from, to, label: label || null, back: Boolean(back), index, side: hint?.exit});
      return;
    }
    if (inside(a) && inside(b)) {
      const id = `jump:${from}:${to}`;  // connector at the source, naming its target
      extra.push({id, shape: "portal", lane: a.lane, stage: b.stage, home: a.stage, target: to, outgoing: true, back: Boolean(back),
                  order: model.nodes.indexOf(a) + 0.5});
      edges.push({from, to: id, label: label || null, back: false, dashed: Boolean(back), index, side: back ? "W" : undefined});
      return;
    }
    if (!inside(a) && !inside(b)) return;
    // A link to another stage stands in the lane of the step inside, one per step and stage.
    const outgoing = inside(a), step = outgoing ? a : b, other = outgoing ? b.stage : a.stage;
    const id = `link:${outgoing ? "out" : "in"}:${step.id}:${other}`;
    if (!extra.some(item => item.id === id)) {
      extra.push({id, shape: "portal", lane: step.lane, stage: other, outgoing, back: Boolean(back),
                  order: model.nodes.indexOf(step) + (outgoing ? 0.5 : -0.5)});
    }
    // Inside this map the link is a step aside, not a loop: dashed when it leads back, laid out as a plain exit.
    edges.push(outgoing ? {from, to: id, label: label || null, back: false, dashed: Boolean(back), index, side: back ? "W" : undefined}
                        : {from: id, to, label: null, back: false, dashed: Boolean(back), index});
  });
  const all = [...nodes, ...extra], linked = new Set(edges.flatMap(edge => [edge.from, edge.to]));
  for (const node of all.filter(node => !linked.has(node.id))) {
    const above = [...all].filter(other => other.order < node.order && linked.has(other.id)).sort((x, y) => y.order - x.order)[0];
    if (above) edges.push({from: above.id, to: node.id, label: null, back: false, hidden: true});
  }
  return {nodes: all, edges, extra};
}

// The checks of one hook of a step, for the card its H opens: the hook, then a fork per check whose "yes" goes right
// to its consequence and whose "no" goes down to the next check, and at the bottom the pass.
function chainGraph(step, flow, number) {
  const stage = nodeById[step].stage, extra = [], edges = [];
  let count = 0;
  const add = (shape, fields) => {
    const id = `chk:${step}:${number}:${count++}`;
    extra.push({id, shape, lane: "checks", stage, order: count, ...fields});
    return id;
  };
  const hook = add("pill", {ru: flow.hook, en: flow.hook, info: {ru: flow.hook, en: flow.hook}});
  let above = hook;
  for (const check of flow.checks) {
    const fork = add("check", {ru: check.ru, en: check.en,
                               info: {ru: `${flow.hook}: ${(check.more || check).ru}`, en: `${flow.hook}: ${(check.more || check).en}`}});
    const outcome = add("outcome", {kind: check.yes.kind, ru: check.yes.ru, en: check.yes.en, info: check.yes.more || {ru: check.yes.ru, en: check.yes.en},
                                    to: check.yes.to || null, again: Boolean(check.yes.again), step});
    edges.push({from: above, to: fork, label: above === hook ? null : {ru: "нет", en: "no"}, back: false},
               {from: fork, to: outcome, label: {ru: "да", en: "yes"}, back: false, side: "E"});
    above = fork;
  }
  const pass = add("outcome", {kind: "pass", ru: flow.pass.ru, en: flow.pass.en, info: flow.pass.more || {ru: flow.pass.ru, en: flow.pass.en},
                               to: flow.pass.to || null, again: false, end: Boolean(flow.pass.end), step});
  edges.push({from: above, to: pass, label: {ru: "нет", en: "no"}, back: false});
  return {nodes: extra, edges, extra};
}

// Which side of a node an edge leaves or enters. A fork leaves by the side facing its target (down in its own lane),
// once per side, unless the model names the exit; a box leaves downwards. An edge from another lane enters by the
// side facing it, one in the same lane from above. A way back loops on the left, or the right when it comes from a
// lane to the right.
function ports(graph, loops = {}) {
  const nodeOf = id => graph.nodes.find(node => node.id === id);
  const lane = id => LANES.indexOf(nodeOf(id).lane);
  const forky = id => ["fork", "check"].includes(nodeOf(id).shape);
  const used = {};
  const take = (id, wanted) => {
    const sides = used[id] ||= new Set();
    const order = {S: ["S", "E", "W"], E: ["E", "S", "W"], W: ["W", "S", "E"]}[wanted];
    const side = forky(id) ? (order.find(s => !sides.has(s)) || wanted) : wanted;
    sides.add(side);
    return side;
  };
  // named exits first, then the main path (no label, or "yes"/"approve"), so it gets the way down
  const rank = edge => edge.side ? 0 : !edge.label || MAIN_LABELS.has(edge.label.ru) ? 1 : 2;
  for (const edge of [...graph.edges].sort((x, y) => rank(x) - rank(y))) {
    const from = lane(edge.from), to = lane(edge.to);
    if (edge.back) {  // a short loop back: on the left, or C-shaped on the right (chosen per view)
      const side = loops[`${edge.from}->${edge.to}`] === "E" ? "E" : "W";
      edge.out = take(edge.from, side); edge.into = side;
      continue;
    }
    const facing = to < from ? "W" : to > from ? "E" : "S";
    const chosen = loops[`${edge.from}->${edge.to}`];
    edge.out = take(edge.from, ["E", "W", "S"].includes(chosen) ? chosen : edge.side || (forky(edge.from) ? facing : "S"));
    // a flowchart enters a step from above; an arrow back to a lane on the left (to the person) by its facing side
    edge.into = to < from && !forky(edge.to) ? "E" : "N";  // a fork's side corners are its exits
  }
}

// A route without jogs: a segment shorter than 3 px between two longer ones is folded into them (the next corner moves
// to stay square), and points on one straight line are merged.
function tidy(points) {
  let out = points.map(point => [...point]);
  for (let i = 1; i + 2 < out.length; i++) {
    const [ax, ay] = out[i], [bx, by] = out[i + 1];
    if (Math.abs(ax - bx) + Math.abs(ay - by) < 3) {
      if (ay === by) out[i + 2][0] = ax; else out[i + 2][1] = ay;  // the following corner moves onto the earlier line
      out.splice(i + 1, 1);
    }
  }
  return out.filter((point, i) => i === 0 || i === out.length - 1
    || !((out[i - 1][0] === point[0] && point[0] === out[i + 1][0]) || (out[i - 1][1] === point[1] && point[1] === out[i + 1][1])));
}

// The arrow as the page draws it (pipeline.html curve()): each corner an arc of radius up to 40 px; here sampled.
function drawn(points) {
  const out = [points[0]];
  for (let i = 1; i < points.length - 1; i++) {
    const [px, py] = points[i - 1], [cx, cy] = points[i], [nx, ny] = points[i + 1];
    const before = Math.hypot(cx - px, cy - py), after = Math.hypot(nx - cx, ny - cy);
    // the last corner leaves ARROW_LEG straight before the arrowhead
    const r = Math.min(40, before / 2, i === points.length - 2 ? Math.max(0, after - ARROW_LEG) : after / 2);
    if (r < 1) { out.push([cx, cy]); continue; }
    const a = [cx - (cx - px) / before * r, cy - (cy - py) / before * r], b = [cx + (nx - cx) / after * r, cy + (ny - cy) / after * r];
    for (let k = 0; k <= 6; k++) {
      const s = k / 6;
      out.push([(1 - s) ** 2 * a[0] + 2 * (1 - s) * s * cx + s * s * b[0], (1 - s) ** 2 * a[1] + 2 * (1 - s) * s * cy + s * s * b[1]]);
    }
  }
  out.push(points.at(-1));
  return out;
}

// A label sits beside the first segment of its edge, close to where the edge leaves. The places are tried in order
// (right of a segment going down, then left; above one going sideways, then below) and the first one that covers no
// node and no label placed before wins (placeLabels, after the layout).
function labelPlaces(points, width) {
  const [[x1, y1], [x2, y2]] = points;
  if (x1 === x2) {
    const top = Math.min(y1, y2) + 4;
    return [[x1 + 6, top, width, 16], [x1 - 6 - width, top, width, 16], [x1 + 6, top + 18, width, 16], [x1 - 6 - width, top + 18, width, 16]];
  }
  const x = x2 > x1 ? x1 + 8 : x1 - 8 - width;
  return [[x, y1 - 19, width, 16], [x, y1 + 3, width, 16]];
}

function size(node) {
  return SIZE[node.shape] || SIZE.box;
}

// name: the view or the hook chain, for messages
async function layOut(graph, name, loops = {}) {
  ports(graph, loops);
  const ordered = [...graph.nodes].sort((a, b) => a.order - b.order);
  // Where a node should stand across its lane: the lane's middle; right of the fork when a side exit in the same lane
  // leads to it; a connector to another stage under the step it hangs on.
  const presetCentre = {};
  const presetX = node => {
    if (presetCentre[node.id] !== undefined) return presetCentre[node.id] - size(node)[0] / 2;
    const into = graph.edges.find(edge => edge.to === node.id && !edge.back);
    const source = into && graph.nodes.find(other => other.id === into.from);
    let centre = LANES.indexOf(node.lane) * LANE_WIDTH + LANE_WIDTH / 2 + (node.lane === "checks" ? 160 : 0);
    if (source && source.lane === node.lane && /^(jump|link):/.test(node.id)) {
      centre = presetX(source) + size(source)[0] / 2 + ({W: -190, E: 190}[into.out] || 0);  // under its step, or beside it
    } else if (source && source.lane === node.lane && into.out === "E") centre += 230;
    // within its own lane, clear of the next one: ELK may still move a node a little
    const left = LANES.indexOf(node.lane) * LANE_WIDTH + size(node)[0] / 2 + 80, right = left + LANE_WIDTH - size(node)[0] - 160;
    centre = Math.min(Math.max(centre, left), right);
    presetCentre[node.id] = centre;
    return centre - size(node)[0] / 2;
  };
  const elkGraph = {
    id: "root",
    layoutOptions: {
      "elk.algorithm": "layered", "elk.direction": "DOWN", "elk.edgeRouting": "ORTHOGONAL",
      "elk.spacing.nodeNode": "36", "elk.layered.spacing.nodeNodeBetweenLayers": "40",
      "elk.spacing.edgeNode": "18", "elk.spacing.edgeEdge": "10", "elk.layered.spacing.edgeNodeBetweenLayers": "16",
      "elk.spacing.edgeLabel": "4", "elk.edgeLabels.placement": "TAIL",
      "elk.layered.cycleBreaking.strategy": "MODEL_ORDER", "elk.layered.considerModelOrder.strategy": "NODES_AND_EDGES",
      ...PLACEMENT,
      "elk.layered.thoroughness": "20",
      "elk.separateConnectedComponents": "false",  // a step without edges (cancel) keeps to its lane, not packed aside
    },
    children: ordered.map((node, index) => {
      const [width, height] = size(node);
      const x = presetX(node), y = index * 110;
      return {
        id: node.id, width, height, x, y,
        layoutOptions: {
          "elk.portConstraints": ["fork", "check"].includes(node.shape) ? "FIXED_POS" : "FIXED_SIDE", "elk.position": `(${x}, ${y})`,
        },
        // H, a top port no edge uses, stays: ELK's placement depends on the set of ports, and the views pass with it
        ports: [["N", 0.5, 0, "NORTH"], ["S", 0.5, 1, "SOUTH"], ["W", 0, 0.5, "WEST"], ["E", 1, 0.5, "EAST"], ["H", 0.92, 0, "NORTH"]].map(([key, fx, fy, side]) =>
          ({id: `${node.id}#${key}`, width: 1, height: 1, x: fx * width, y: fy * height, layoutOptions: {"elk.port.side": side}})),
      };
    }),
    // A way back goes to ELK reversed: it lays the path out downwards and draws the loop beside it.
    edges: graph.edges.map((edge, index) => ({
      id: `e${index}`,
      sources: [edge.back ? `${edge.to}#${edge.into}` : `${edge.from}#${edge.out}`],
      targets: [edge.back ? `${edge.from}#${edge.out}` : `${edge.to}#${edge.into}`],

    })),
  };
  let result;
  try {
    result = await new ELK().layout(elkGraph);
  } catch (error) {
    throw new Error(`ELK failed on ${name}: ${String(error?.message || error).slice(0, 300)}`);
  }
  const placed = Object.fromEntries(result.children.map(child => [child.id, [child.x, child.y, child.width, child.height]]));
  const edges = graph.edges.map((edge, index) => {
    const laid = result.edges.find(item => item.id === `e${index}`);
    const section = laid.sections[0];
    let points = [section.startPoint, ...(section.bendPoints || []), section.endPoint].map(point => [point.x, point.y]);
    if (edge.back) points = points.reverse();
    points = tidy(points.map(([x, y]) => [Math.round(x), Math.round(y)]));
    return {from: edge.from, to: edge.to, label: edge.label, back: edge.back, dashed: Boolean(edge.dashed), into: edge.into,
            hidden: Boolean(edge.hidden), points,
            places: edge.label ? labelPlaces(points, Math.max(labelWidth(edge.label.ru), labelWidth(edge.label.en))) : null, box: null};
  });
  // A check's "yes" goes straight to the right, its consequence on the check's own row (a layered layout would put
  // it a layer lower): the space right of a check is the chain's own.
  for (const edge of edges.filter(edge => edge.from.startsWith("chk:") && graph.edges.find(e => e.from === edge.from && e.to === edge.to).side === "E")) {
    const [fx, fy, fw, fh] = placed[edge.from], outcome = placed[edge.to];
    const box = [Math.max(outcome[0], fx + fw + 40), Math.round(fy + fh / 2 - outcome[3] / 2), outcome[2], outcome[3]];
    const line = [fx + fw, Math.round(fy + fh / 2) - 1, box[0] - fx - fw, 2];
    const clash = Object.entries(placed).some(([id, other]) => id !== edge.from && id !== edge.to
      && (overlaps(box, other) || overlaps(line, other)));
    if (clash) continue;  // the space is taken: ELK's own place stays
    Object.assign(outcome, box);
    edge.points = [[fx + fw, line[1] + 1], [box[0], line[1] + 1]];
    edge.into = "W";
    if (edge.label) edge.places = labelPlaces(edge.points, Math.max(labelWidth(edge.label.ru), labelWidth(edge.label.en)));
  }
  const meets = (a, b) => a[0] < b[0] + b[2] && b[0] < a[0] + a[2] && a[1] < b[1] + b[3] && b[1] < a[1] + a[3];
  const taken = Object.values(placed);
  for (const edge of edges.filter(edge => edge.places)) {
    edge.box = edge.places.find(box => !taken.some(other => meets(box, other))) || edge.places[0];
    taken.push(edge.box);
    delete edge.places;
  }
  return {graph, placed, edges, width: Math.ceil(result.width), height: Math.ceil(result.height)};
}

// Wide lanes give ELK room to route; the free columns left between the nodes are then narrowed to GAP. The map is
// monotone in x, so right angles, the order of things and the absence of crossings stay as ELK made them.
const GAP = 48;
function compact(laid) {
  const busy = [...Object.values(laid.placed), ...laid.edges.filter(edge => edge.box).map(edge => edge.box)]
    .map(([x, , w]) => [x - 24, x + w + 24]).sort((a, b) => a[0] - b[0]);
  const merged = [];
  for (const [a, b] of busy) {
    if (merged.length && a <= merged.at(-1)[1]) merged.at(-1)[1] = Math.max(merged.at(-1)[1], b); else merged.push([a, b]);
  }
  const free = [];  // [from, to] in the old x, each shrunk to GAP
  for (let i = 1; i < merged.length; i++) if (merged[i][0] - merged[i - 1][1] > GAP) free.push([merged[i - 1][1], merged[i][0]]);
  const map = x => {
    let shift = 0;
    for (const [a, b] of free) {
      if (x >= b) shift += (b - a) - GAP;
      else if (x > a) return Math.round(x - shift - (x - a) + (x - a) * GAP / (b - a));
    }
    return Math.round(x - shift);
  };
  for (const box of Object.values(laid.placed)) { const right = map(box[0] + box[2]); box[0] = map(box[0]); box[2] = right - box[0]; }
  for (const edge of laid.edges) {
    edge.points = edge.points.map(([x, y]) => [map(x), y]);
    if (edge.box) edge.box = [map(edge.box[0]), edge.box[1], edge.box[2], edge.box[3]];
  }
  laid.width = map(laid.width);
  // and the map starts at its first step, not after an empty margin
  shift(laid, -Infinity, 24 - Math.min(...Object.values(laid.placed).map(box => box[0]),
                                       ...laid.edges.flatMap(edge => edge.points.map(point => point[0]))));
}

// Moves everything at or right of x by dx: steps, routes, labels. Right angles and order stay.
function shift(laid, x, dx) {
  for (const box of Object.values(laid.placed)) if (box[0] >= x) box[0] += dx;
  for (const edge of laid.edges) {
    edge.points = edge.points.map(([px, py]) => [px >= x ? px + dx : px, py]);
    if (edge.box && edge.box[0] >= x) edge.box = [edge.box[0] + dx, ...edge.box.slice(1)];
  }
  laid.width += dx;
}

// A long edge goes through dummy points ELK sets at a layer's edge, so it can run far out and back. When a short
// route (straight down, or down-across-down above the target or below the source) touches no step and crosses no
// other arrow, it replaces ELK's.
function shortcut(laid, graph) {
  const length = points => points.slice(1).reduce((sum, [x, y], i) => sum + Math.abs(x - points[i][0]) + Math.abs(y - points[i][1]), 0);
  const hitsNode = (points, edge) => Object.entries(laid.placed).some(([id, box]) => id !== edge.from && id !== edge.to
    && points.slice(1).some(([x2, y2], i) => {
      const [x1, y1] = points[i], segment = [Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1) || 1, Math.abs(y2 - y1) || 1];
      return overlaps(segment, [box[0] - 8, box[1] - 8, box[2] + 16, box[3] + 16]);
    }));
  const cross = ([[ax, ay], [bx, by]], [[cx, cy], [dx, dy]]) => {
    const d = (bx - ax) * (dy - cy) - (by - ay) * (dx - cx);
    if (Math.abs(d) < 1e-9) return false;
    const s = ((cx - ax) * (dy - cy) - (cy - ay) * (dx - cx)) / d, u = ((cx - ax) * (by - ay) - (cy - ay) * (bx - ax)) / d;
    return s > 0.01 && s < 0.99 && u > 0.01 && u < 0.99;
  };
  const segs = points => points.slice(1).map((point, i) => [points[i], point]);
  for (const edge of laid.edges.filter(edge => !edge.hidden && !edge.back)) {
    const [s, e] = [edge.points[0], edge.points.at(-1)];
    const direct = Math.abs(e[0] - s[0]) + Math.abs(e[1] - s[1]);
    if (length(edge.points) <= 2 * direct + 160 || e[1] <= s[1]) continue;
    const middle = Math.round((s[0] + e[0]) / 2);
    // into a side the last leg runs across, at the height of the port; from above it runs down
    const candidates = (edge.into === "E" || edge.into === "W"
      ? [[s, [middle, s[1]], [middle, e[1]], e], [s, [s[0], e[1]], e]]
      : [Math.abs(e[0] - s[0]) <= 2 ? [s, [s[0], e[1]]] : null,
         [s, [s[0], e[1] - 18], [e[0], e[1] - 18], e], [s, [s[0], s[1] + 16], [e[0], s[1] + 16], e]]).filter(Boolean);
    const others = laid.edges.filter(other => other !== edge && !other.hidden && other.from !== edge.from && other.to !== edge.to);
    const fit = candidates.find(points => !hitsNode(points, edge)
      && !others.some(other => segs(points).some(a => segs(other.points).some(b => cross(a, b)))));
    if (fit) {
      edge.points = tidy(fit.map(([x, y]) => [Math.round(x), Math.round(y)]));
      if (edge.label) {  // the first place clear of the steps and of the other labels, as layOut places them
        const taken = [...Object.values(laid.placed), ...laid.edges.filter(other => other !== edge && other.box).map(other => other.box)];
        const places = labelPlaces(edge.points, Math.max(labelWidth(edge.label.ru), labelWidth(edge.label.en)));
        edge.box = places.find(box => !taken.some(other => overlaps(box, other))) || places[0];
      }
    }
  }
}

// The rules the page promises for every arrow, on the curves it draws: at most four bends, no detour, no step or other
// arrow crossed, labels clear of steps and of each other, the main path downwards.
function routeProblems(graph, placed, edges) {
  const problems = [];
  const where = id => placed[id];
  const inset = (box, by) => [box[0] + by, box[1] + by, box[2] - 2 * by, box[3] - 2 * by];
  const meets = (a, b) => a[0] < b[0] + b[2] && b[0] < a[0] + a[2] && a[1] < b[1] + b[3] && b[1] < a[1] + a[3];
  const shown = edges.filter(edge => !edge.hidden);
  for (const edge of shown) {
    if (edge.points.length - 2 > 4) problems.push(`${edge.from}->${edge.to} bends ${edge.points.length - 2} times`);
    // no detour: the route is at most twice the way between its ends, plus room to go round one step
    const [[sx, sy], [ex, ey]] = [edge.points[0], edge.points.at(-1)];
    const length = edge.points.slice(1).reduce((sum, [x, y], i) => sum + Math.abs(x - edge.points[i][0]) + Math.abs(y - edge.points[i][1]), 0);
    if (length > 2 * (Math.abs(ex - sx) + Math.abs(ey - sy)) + 160) problems.push(`${edge.from}->${edge.to} makes a detour (${Math.round(length)} px)`);
    const line = drawn(edge.points);
    for (let i = 1; i < line.length; i++) {
      const [x1, y1] = line[i - 1], [x2, y2] = line[i];
      const segment = [Math.min(x1, x2), Math.min(y1, y2), Math.abs(x2 - x1) || 1, Math.abs(y2 - y1) || 1];
      for (const node of graph.nodes) {
        if (node.id === edge.from || node.id === edge.to) continue;
        if (meets(segment, inset(where(node.id), 3))) problems.push(`${edge.from}->${edge.to} crosses ${node.id}`);
      }
    }
    if (edge.box) {
      for (const node of graph.nodes) if (meets(edge.box, inset(where(node.id), 1))) problems.push(`label of ${edge.from}->${edge.to} covers ${node.id}`);
    }
    // the arrowhead meets its step square: the last leg runs across into a side, down into the top, long enough to show
    const [[px, py], [qx, qy]] = edge.points.slice(-2);
    const across = edge.into === "E" || edge.into === "W";
    if (edge.into && (across ? py !== qy : px !== qx)) problems.push(`${edge.from}->${edge.to} does not meet its step square`);
    else if (edge.into) {
      // what stays straight before the arrowhead once the last corner is drawn as an arc (drawn(): r <= 40 and half a leg)
      const last = Math.abs(qx - px) + Math.abs(qy - py);
      const before = edge.points.length > 2 ? Math.hypot(px - edge.points.at(-3)[0], py - edge.points.at(-3)[1]) : 0;
      const straight = edge.points.length > 2 ? last - Math.min(40, before / 2, Math.max(0, last - ARROW_LEG)) : last;
      if (straight < ARROW_LEG) problems.push(`${edge.from}->${edge.to} ends in a leg too short (${Math.round(straight)} px straight)`);
    }
    const main = !edge.back && (!edge.label || MAIN_LABELS.has(edge.label.ru)) && !/^(link|jump):/.test(edge.to);
    if (main && edge.points.at(-1)[1] < edge.points[0][1]) problems.push(`${edge.from}->${edge.to} goes up on the main path`);
  }
  // two arrows cross where a segment of one passes a segment of the other, away from the steps they share
  const segments = edge => { const line = drawn(edge.points); return line.slice(1).map((point, i) => [line[i], point]); };
  const crosses = ([[ax, ay], [bx, by]], [[cx, cy], [dx, dy]]) => {
    const d = (bx - ax) * (dy - cy) - (by - ay) * (dx - cx);
    if (Math.abs(d) < 1e-9) return false;
    const s = ((cx - ax) * (dy - cy) - (cy - ay) * (dx - cx)) / d, u = ((cx - ax) * (by - ay) - (cy - ay) * (bx - ax)) / d;
    return s > 0.02 && s < 0.98 && u > 0.02 && u < 0.98;
  };
  for (let i = 0; i < shown.length; i++) for (let j = i + 1; j < shown.length; j++) {
    const a = shown[i], b = shown[j];
    if (a.from === b.from || a.to === b.to) continue;  // a fork's exits and the ways into one step meet by design
    if (segments(a).some(sa => segments(b).some(sb => crosses(sa, sb)))) problems.push(`${a.from}->${a.to} crosses ${b.from}->${b.to}`);
  }
  const boxes = edges.filter(edge => edge.box);
  for (let i = 0; i < boxes.length; i++) for (let j = i + 1; j < boxes.length; j++) {
    if (meets(boxes[i].box, boxes[j].box)) problems.push(`labels of ${boxes[i].from}->${boxes[i].to} and ${boxes[j].from}->${boxes[j].to} overlap`);
  }
  return problems;
}

// A view: lanes and stage bands from where the nodes landed, and the rules of the lanes and the arrows.
function finish(view, laid) {
  shortcut(laid, laid.graph);
  compact(laid);
  const {graph, placed, edges} = laid;
  const problems = [];
  const where = id => placed[id];
  // the three lanes of the path in every view: one without steps here is a narrow empty column at its place
  const EMPTY = 128;  // room for the lane's name in two lines of 20 px
  for (const name of ["human", "agent", "tools"]) {
    if (graph.nodes.some(node => node.lane === name)) continue;
    const before = graph.nodes.filter(node => LANES.indexOf(node.lane) < LANES.indexOf(name)).map(node => where(node.id));
    const after = (laid.empty || []).map(([, x, w]) => x + w + 12);  // past an empty lane already put in
    const cut = Math.max(before.length ? Math.max(...before.map(b => b[0] + b[2])) + 24 : 0, ...after);
    shift(laid, cut, EMPTY + 24);
    laid.empty = [...(laid.empty || []), [name, cut + 12, EMPTY]];
  }
  // the lanes with steps, each from its leftmost to its rightmost step
  const lanes = LANES.map(name => {
    const boxes = graph.nodes.filter(node => node.lane === name).map(node => where(node.id));
    if (!boxes.length) return null;
    return [name, Math.min(...boxes.map(b => b[0])) - 12, Math.max(...boxes.map(b => b[0] + b[2])) + 12];
  }).filter(Boolean);
  for (const [name, x, w] of laid.empty || []) lanes.push([name, x, x + w]);
  lanes.sort((a, b) => LANES.indexOf(a[0]) - LANES.indexOf(b[0]));
  for (let index = 1; index < lanes.length; index++) {
    if (lanes[index][1] < lanes[index - 1][2]) problems.push(`lanes ${lanes[index - 1][0]} and ${lanes[index][0]} overlap`);
  }
  for (const node of graph.nodes) {
    const [x, , w] = where(node.id), band = lanes.find(lane => lane[0] === node.lane);
    if (x < band[1] || x + w > band[2]) problems.push(`${node.id} leaves its lane ${node.lane}`);
  }
  problems.push(...routeProblems(graph, placed, edges));
  const bands = view === "all" ? model.stages.map(stage => {
    // The stage's own steps: a connector hangs on a step and may reach into the next band.
    const ys = graph.nodes.filter(node => node.stage === stage.id && byIdIn(node.id)).map(node => where(node.id));
    return [stage.id, Math.min(...ys.map(b => b[1])) - 20, Math.max(...ys.map(b => b[1] + b[3])) + 20];
  }) : [];
  for (let index = 1; index < bands.length; index++) {
    if (bands[index][1] < bands[index - 1][2]) problems.push(`stages ${bands[index - 1][0]} and ${bands[index][0]} overlap`);
  }
  return {
    entry: {
      view, width: Math.max(laid.width, lanes.at(-1)[2] + 16), height: laid.height,
      lanes: lanes.map(([name, x1, x2]) => [name, Math.round(x1), Math.round(x2 - x1)]),
      bands: bands.map(([id, y1, y2]) => [id, Math.round(y1), Math.round(y2 - y1)]),
      nodes: Object.fromEntries(graph.nodes.map(node => [node.id, where(node.id).map(Math.round)])),
      extra: graph.extra, edges,
    },
    problems: problems.map(problem => `${view}: ${problem}`),
  };
}

// One hook's chain: the rules of the arrows, and its size from what it holds.
function chainPart(name, laid) {
  shortcut(laid, laid.graph);
  compact(laid);
  const {graph, placed, edges} = laid;
  const boxes = [...Object.values(placed), ...edges.filter(edge => edge.box).map(edge => edge.box),
                 ...edges.filter(edge => !edge.hidden).flatMap(edge => edge.points.map(([x, y]) => [x, y, 0, 0]))];
  return {
    entry: {
      width: Math.ceil(Math.max(...boxes.map(b => b[0] + b[2]))) + 24, height: Math.ceil(Math.max(...boxes.map(b => b[1] + b[3]))) + 12,
      nodes: Object.fromEntries(graph.nodes.map(node => [node.id, placed[node.id].map(Math.round)])),
      extra: graph.extra, edges,
    },
    problems: routeProblems(graph, placed, edges).map(problem => `${name}: ${problem}`),
  };
}

// Every edge starts by the rules of ports(); an edge named in a broken rule then tries the other exits (a loop back:
// the other side, then a connector), and a choice stays when it breaks fewer rules. Two passes at most.
async function search(name, makeGraph, judge) {
  const loops = {};
  let best = judge(await layOut(makeGraph(loops), name, loops));
  const graph = makeGraph({});
  for (let pass = 0; pass < 2 && best.problems.length; pass++) {
    const named = new Set(best.problems.flatMap(problem => problem.match(/[\w:]+->[\w:]+/g) || []));
    for (const edge of graph.edges.filter(edge => named.has(`${edge.from}->${edge.to}`))) {
      const styles = edge.back ? ["E", "W", "connector"] : ["S", "E", "W", "connector"];  // connector: between stages, whole path
      for (const style of styles) {
        if (!best.problems.length) break;
        const key = `${edge.from}->${edge.to}`, trial = {...loops, [key]: style};
        const tried = judge(await layOut(makeGraph(trial), name, trial));
        if (tried.problems.length < best.problems.length) { best = tried; loops[key] = style; }
      }
    }
  }
  return best;
}

const entries = [], problems = [], chains = {};
for (const view of [...model.stages.map(stage => stage.id), "all"]) {
  const best = await search(view, loops => viewGraph(view, loops), laid => finish(view, laid));
  entries.push(best.entry);
  problems.push(...best.problems);
}
// The hooks of a step stand one under another in its card.
const CHAIN_GAP = 28;
for (const step of model.nodes.filter(node => model.hookflows.some(flow => flow.node === node.id))) {
  const card = {width: 0, height: 0, nodes: {}, extra: [], edges: []};
  const flows = model.hookflows.filter(flow => flow.node === step.id);
  for (const [number, flow] of flows.entries()) {
    const name = `${step.id} ${flow.hook}`;
    const best = await search(name, () => chainGraph(step.id, flow, number), laid => chainPart(name, laid));
    problems.push(...best.problems);
    const top = card.height ? card.height + CHAIN_GAP : 0, part = best.entry;
    for (const [id, [x, y, w, h]] of Object.entries(part.nodes)) card.nodes[id] = [x, y + top, w, h];
    for (const edge of part.edges) {
      card.edges.push({...edge, points: edge.points.map(([x, y]) => [x, y + top]),
                       box: edge.box && [edge.box[0], edge.box[1] + top, edge.box[2], edge.box[3]]});
    }
    card.extra.push(...part.extra);
    card.width = Math.max(card.width, part.width);
    card.height = top + part.height;
  }
  chains[step.id] = card;
}
if (problems.length) {
  console.error(`layout rules broken (${problems.length}):\n- ` + problems.join("\n- "));
  process.exitCode = 1;
}
const sha = crypto.createHash("sha256").update(modelText.replace(/\r\n/g, "\n")).digest("hex");
const block = `\n{"model_sha256": "${sha}", "views": [\n${entries.map(entry => JSON.stringify(entry)).join(",\n")}\n], "chains": {\n`
  + Object.entries(chains).map(([step, chain]) => `${JSON.stringify(step)}: ${JSON.stringify(chain)}`).join(",\n") + `\n}}\n`;
const updated = LAYOUT_BLOCK.test(page) ? page.replace(LAYOUT_BLOCK, (_, open, __, close) => open + block + close)
  : page.replace(/(<script type="application\/json" id="model">[\s\S]*?<\/script>)/, `$1\n<script type="application/json" id="layout">${block}</script>`);
if (process.argv.includes("--write-anyway") || !problems.length) fs.writeFileSync(PAGE, updated);
console.log(`${entries.length} views, ${Object.keys(chains).length} hook cards, ${problems.length} problems${problems.length && !process.argv.includes("--write-anyway") ? ", page not written" : ""}`);
