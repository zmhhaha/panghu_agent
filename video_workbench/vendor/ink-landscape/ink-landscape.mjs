// src/brush-state.ts
var channels = ["pressure", "side", "angle", "dryness", "inkLoad"];
function copyStrokeBrush(brush) {
  if (!brush || brush.version !== 1) throw new RangeError("Unsupported brush version");
  if (!Array.isArray(brush.controls) || brush.controls.length > 128) throw new RangeError("brush.controls supports at most 128 controls");
  let previous = -1;
  const controls = brush.controls.map((control) => {
    if (!control || !Number.isFinite(control.at) || control.at < 0 || control.at > 1 || control.at <= previous) {
      throw new RangeError("brush control positions must be strictly increasing in 0..1");
    }
    previous = control.at;
    const result = { at: control.at };
    for (const key of channels) {
      const value = control[key];
      if (value === void 0) continue;
      if (typeof value !== "number" || !Number.isFinite(value) || key !== "angle" && (value < 0 || value > 1)) {
        throw new RangeError(`brush.${key} must be finite${key === "angle" ? "" : " and in 0..1"}`);
      }
      result[key] = value;
    }
    return Object.freeze(result);
  });
  return Object.freeze({ version: 1, controls: Object.freeze(controls) });
}
function brushStateAt(brush, at3, defaults3) {
  const result = { ...defaults3 };
  for (const key of channels) {
    let leftAt = 0, leftValue = defaults3[key], rightAt = 1, rightValue = defaults3[key];
    for (const control of brush.controls) {
      const value = control[key];
      if (value === void 0) continue;
      if (control.at <= at3) {
        leftAt = control.at;
        leftValue = value;
      }
      if (control.at >= at3) {
        rightAt = control.at;
        rightValue = value;
        break;
      }
    }
    const fraction = rightAt === leftAt ? 0 : Math.max(0, Math.min(1, (at3 - leftAt) / (rightAt - leftAt)));
    const eased = fraction * fraction * (3 - 2 * fraction);
    result[key] = leftValue * (1 - eased) + rightValue * eased;
  }
  return result;
}

// src/cun-techniques.ts
var CUN_TECHNIQUES = Object.freeze([
  "pima",
  "axe",
  "zhedai",
  "jiesuo",
  "luanchai",
  "niumao",
  "cloud-study",
  "point-study",
  "heye"
]);
var REGION_CUN_TECHNIQUES = Object.freeze(["pima", "axe"]);
var AUTHORED_CUN_TECHNIQUES = CUN_TECHNIQUES;
function isRegionCunTechnique(value) {
  return typeof value === "string" && REGION_CUN_TECHNIQUES.includes(value);
}
function isAuthoredCunTechnique(value) {
  return typeof value === "string" && AUTHORED_CUN_TECHNIQUES.includes(value);
}

// src/core.ts
var TAU = Math.PI * 2;
var EPSILON = 1e-9;
var MAX_GENERATED_MARKS = 1e4;
var MAX_RESAMPLED_POINTS = 1e5;
function finite(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new TypeError(`${name} must be a finite number`);
  }
  return value;
}
function positive(value, name) {
  finite(value, name);
  if (value <= 0) throw new RangeError(`${name} must be greater than zero`);
  return value;
}
function bounded(value, name, min = 0, max = 1) {
  finite(value, name);
  if (value < min || value > max) throw new RangeError(`${name} must be between ${min} and ${max}`);
  return value;
}
function integer(value, name) {
  finite(value, name);
  if (!Number.isSafeInteger(value)) throw new RangeError(`${name} must be a safe integer`);
  return value;
}
function seedValue(value) {
  return integer(value, "seed") >>> 0;
}
function text(value, name) {
  if (typeof value !== "string" || !value.trim()) throw new TypeError(`${name} must be a nonempty string`);
  return value;
}
function hashText(value) {
  let hash13 = 2166136261;
  for (let i = 0; i < value.length; i++) {
    hash13 = Math.imul(hash13 ^ value.charCodeAt(i), 16777619);
  }
  return hash13 >>> 0;
}
function createRandom(seed2) {
  let state = seedValue(seed2);
  return () => {
    state = state + 1831565813 >>> 0;
    let word = state;
    word = Math.imul(word ^ word >>> 15, word | 1);
    word ^= word + Math.imul(word ^ word >>> 7, word | 61);
    return ((word ^ word >>> 14) >>> 0) / 4294967296;
  };
}
function copyPoint(point2, name) {
  if (!point2 || typeof point2 !== "object") throw new TypeError(`${name} must be a point`);
  return Object.freeze({ x: finite(point2.x, `${name}.x`), y: finite(point2.y, `${name}.y`) });
}
function copyInkPoint(point2, name) {
  const coordinates = copyPoint(point2, name);
  return point2.pressure === void 0 ? coordinates : Object.freeze({
    ...coordinates,
    pressure: bounded(point2.pressure, `${name}.pressure`)
  });
}
function pathLength(points) {
  let length = 0;
  for (let i = 1; i < points.length; i++) {
    const a = points[i - 1];
    const b = points[i];
    length += Math.hypot(b.x - a.x, b.y - a.y);
  }
  return length;
}
function copyPath(points) {
  if (!Array.isArray(points) || points.length < 2) throw new RangeError("A stroke requires at least two points");
  const copy = points.map((point2, i) => copyInkPoint(point2, `points[${i}]`));
  const length = pathLength(copy);
  if (!Number.isFinite(length) || length <= EPSILON) throw new RangeError("A stroke must have finite, nonzero length");
  return Object.freeze(copy);
}
function signedArea(points) {
  let twiceArea = 0;
  const origin = points[0];
  for (let i = 1; i < points.length - 1; i++) {
    const a = points[i];
    const b = points[i + 1];
    twiceArea += (a.x - origin.x) * (b.y - origin.y) - (a.y - origin.y) * (b.x - origin.x);
  }
  return twiceArea / 2;
}
function copyPolygon(points, name = "outline") {
  if (!Array.isArray(points) || points.length < 3) throw new RangeError(`${name} requires at least three points`);
  const copy = points.map((point2, i) => copyPoint(point2, `${name}[${i}]`));
  const area = signedArea(copy);
  if (!Number.isFinite(area) || Math.abs(area) <= EPSILON) throw new RangeError(`${name} must have finite, nonzero area`);
  return Object.freeze(copy);
}
function pointInPolygon(point2, polygon5) {
  copyPoint(point2, "point");
  if (!Array.isArray(polygon5) || polygon5.length < 3) throw new RangeError("polygon requires at least three points");
  let inside4 = false;
  for (let i = 0, j = polygon5.length - 1; i < polygon5.length; j = i++) {
    const a = polygon5[j];
    const b = polygon5[i];
    finite(a.x, "polygon.x");
    finite(a.y, "polygon.y");
    finite(b.x, "polygon.x");
    finite(b.y, "polygon.y");
    const dx = b.x - a.x;
    const dy = b.y - a.y;
    const cross2 = (point2.x - a.x) * dy - (point2.y - a.y) * dx;
    const edgeLength = Math.hypot(dx, dy);
    if (edgeLength > 0 && Math.abs(cross2) <= EPSILON * Math.max(1, edgeLength) && point2.x >= Math.min(a.x, b.x) - EPSILON && point2.x <= Math.max(a.x, b.x) + EPSILON && point2.y >= Math.min(a.y, b.y) - EPSILON && point2.y <= Math.max(a.y, b.y) + EPSILON) return true;
    if (a.y > point2.y !== b.y > point2.y && point2.x < (b.x - a.x) * (point2.y - a.y) / (b.y - a.y) + a.x) inside4 = !inside4;
  }
  return inside4;
}
function resamplePath(points, spacing) {
  positive(spacing, "spacing");
  const source2 = copyPath(points);
  const total = pathLength(source2);
  const steps = Math.ceil(total / spacing);
  if (steps + 1 > MAX_RESAMPLED_POINTS) throw new RangeError("Resampling would exceed 100000 points; increase spacing");
  const result = [{ ...source2[0] }];
  let segment = 1;
  let walked = 0;
  for (let sample = 1; sample < steps; sample++) {
    const distance3 = sample * spacing;
    while (segment < source2.length - 1) {
      const a2 = source2[segment - 1];
      const b2 = source2[segment];
      const length2 = Math.hypot(b2.x - a2.x, b2.y - a2.y);
      if (walked + length2 >= distance3 && length2 > 0) break;
      walked += length2;
      segment++;
    }
    const a = source2[segment - 1];
    const b = source2[segment];
    const length = Math.hypot(b.x - a.x, b.y - a.y);
    const u = length === 0 ? 1 : Math.min(1, Math.max(0, (distance3 - walked) / length));
    const point2 = {
      x: a.x + (b.x - a.x) * u,
      y: a.y + (b.y - a.y) * u,
      pressure: (a.pressure ?? 1) + ((b.pressure ?? 1) - (a.pressure ?? 1)) * u
    };
    result.push(point2);
  }
  result.push({ ...source2[source2.length - 1] });
  return result;
}
function timing(options) {
  const start = finite(options.start ?? 0, "start");
  const duration = finite(options.duration ?? 0, "duration");
  if (start < 0 || duration < 0) throw new RangeError("start and duration must be nonnegative");
  if (!Number.isFinite(start + duration)) throw new RangeError("start + duration must be finite");
  return { start, duration };
}
function strokeMark(id2, points, options, fallbackSeed) {
  const nib = options.nib ?? "round";
  if (nib !== "round" && nib !== "flat") throw new RangeError("nib must be round or flat");
  if (options.smoothing !== void 0 && options.smoothing !== "linear" && options.smoothing !== "catmull-rom") {
    throw new RangeError("smoothing must be linear or catmull-rom");
  }
  const mark2 = {
    kind: "stroke",
    id: text(id2, "id"),
    points: copyPath(points),
    width: positive(options.width ?? 8, "width"),
    ink: text(options.ink ?? "#20251f", "ink"),
    opacity: bounded(options.opacity ?? 0.85, "opacity"),
    dryness: bounded(options.dryness ?? 0.25, "dryness"),
    nib,
    tipAngle: finite(options.tipAngle ?? 0, "tipAngle"),
    ...options.smoothing === void 0 ? {} : { smoothing: options.smoothing },
    seed: seedValue(options.seed ?? fallbackSeed),
    ...timing(options),
    ...options.clip === void 0 ? {} : { clip: copyPolygon(options.clip, "clip") },
    ...options.brush === void 0 ? {} : { brush: copyStrokeBrush(options.brush) }
  };
  return Object.freeze(mark2);
}
function createInkScene(options) {
  const width = positive(options.width, "width");
  const height = positive(options.height, "height");
  const seed2 = seedValue(options.seed ?? 1);
  const background = text(options.background ?? "#f2efe5", "background");
  const marks = [];
  const ids = /* @__PURE__ */ new Set();
  function availableId(kind) {
    let serial = marks.length + 1;
    while (ids.has(`${kind}-${serial}`)) serial++;
    return `${kind}-${serial}`;
  }
  function assertUnused(id2) {
    text(id2, "id");
    if (ids.has(id2)) throw new RangeError(`Duplicate mark id: ${id2}`);
  }
  const builder = {
    stroke(points, strokeOptions = {}) {
      const id2 = strokeOptions.id ?? availableId("stroke");
      assertUnused(id2);
      const mark2 = strokeMark(id2, points, strokeOptions, seed2 ^ hashText(id2));
      marks.push(mark2);
      ids.add(id2);
      return mark2;
    },
    wash(outline, washOptions = {}) {
      const id2 = washOptions.id ?? availableId("wash");
      assertUnused(id2);
      const passes = integer(washOptions.passes ?? 4, "passes");
      bounded(passes, "passes", 1, 32);
      const mark2 = Object.freeze({
        kind: "wash",
        id: id2,
        outline: copyPolygon(outline),
        ink: text(washOptions.ink ?? "#30372e", "ink"),
        opacity: bounded(washOptions.opacity ?? 0.22, "opacity"),
        roughness: bounded(washOptions.roughness ?? 0.45, "roughness"),
        passes,
        seed: seedValue(washOptions.seed ?? seed2 ^ hashText(id2)),
        ...timing(washOptions)
      });
      marks.push(mark2);
      ids.add(id2);
      return mark2;
    },
    cun(outline, cunOptions = {}) {
      const region = copyPolygon(outline);
      const technique = cunOptions.technique ?? "pima";
      if (!isRegionCunTechnique(technique)) throw new RangeError("technique must be pima or axe");
      const count = integer(cunOptions.count ?? 56, "count");
      bounded(count, "count", 0, MAX_GENERATED_MARKS);
      const length = positive(cunOptions.length ?? Math.min(width, height) * 0.16, "length");
      const prefix2 = text(cunOptions.idPrefix ?? availableId(technique), "idPrefix");
      const baseSeed = seedValue(cunOptions.seed ?? seed2 ^ hashText(prefix2));
      const random = createRandom(baseSeed);
      const baseDirection = copyPoint(cunOptions.direction ?? { x: 0.25, y: 1 }, "direction");
      if (Math.hypot(baseDirection.x, baseDirection.y) <= EPSILON) throw new RangeError("direction must be nonzero");
      if (cunOptions.flow !== void 0 && typeof cunOptions.flow !== "function") throw new TypeError("flow must be a function");
      strokeMark(`${prefix2}-validation`, [{ x: 0, y: 0 }, { x: 0, y: 1 }], cunOptions, baseSeed);
      for (let i = 0; i < count; i++) assertUnused(`${prefix2}-${i + 1}`);
      let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
      for (const point2 of region) {
        minX = Math.min(minX, point2.x);
        maxX = Math.max(maxX, point2.x);
        minY = Math.min(minY, point2.y);
        maxY = Math.max(maxY, point2.y);
      }
      const generated = [];
      let attempts = 0;
      const attemptLimit = Math.max(2e3, count * 200);
      while (generated.length < count) {
        if (++attempts > attemptLimit) throw new RangeError("Could not sample this region within the bounded attempt budget; simplify or split the polygon");
        const origin = { x: minX + random() * (maxX - minX), y: minY + random() * (maxY - minY) };
        if (!pointInPolygon(origin, region)) continue;
        const index = generated.length;
        const markLength = length * (0.45 + random() * 0.75);
        const bend = (random() - 0.5) * markLength * (technique === "pima" ? 0.28 : 0.08);
        const steps = technique === "pima" ? 8 : 4;
        const phase = random() * TAU;
        const path5 = [];
        let x = origin.x;
        let y = origin.y;
        for (let step = 0; step <= steps; step++) {
          const t = step / steps;
          const direction = copyPoint(cunOptions.flow === void 0 ? baseDirection : cunOptions.flow(Object.freeze({ x, y })), "flow direction");
          const magnitude = Math.hypot(direction.x, direction.y);
          if (!Number.isFinite(magnitude) || magnitude <= EPSILON) throw new RangeError("flow direction must have finite, nonzero length");
          const dx = direction.x / magnitude;
          const dy = direction.y / magnitude;
          const offset = Math.sin(t * Math.PI) * bend + Math.sin(t * TAU + phase) * markLength * 0.018;
          const pressure = technique === "pima" ? 0.12 + 0.76 * Math.sin(Math.PI * (0.08 + t * 0.86)) : 0.08 + 0.9 * Math.pow(1 - t, 0.7);
          path5.push({ x: x - dy * offset, y: y + dx * offset, pressure });
          x += dx * markLength / steps;
          y += dy * markLength / steps;
        }
        const id2 = `${prefix2}-${index + 1}`;
        const markOptions = {
          ...cunOptions,
          width: cunOptions.width ?? (technique === "pima" ? 2.2 : 10),
          dryness: cunOptions.dryness ?? (technique === "pima" ? 0.62 : 0.38),
          nib: cunOptions.nib ?? (technique === "pima" ? "round" : "flat"),
          tipAngle: cunOptions.tipAngle ?? Math.atan2(baseDirection.y, baseDirection.x) - 0.55,
          seed: (baseSeed ^ hashText(id2)) >>> 0,
          clip: region
        };
        generated.push(strokeMark(id2, path5, markOptions, baseSeed));
      }
      for (const mark2 of generated) {
        marks.push(mark2);
        ids.add(mark2.id);
      }
      return Object.freeze(generated);
    },
    snapshot() {
      return Object.freeze({ version: 1, width, height, seed: seed2, background, marks: Object.freeze([...marks]) });
    }
  };
  return Object.freeze(builder);
}

// src/path.ts
var EPSILON2 = 1e-9;
var MAX_STEPS = 8192;
var TABLE_BUDGET = 32768;
function finite2(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new TypeError(`${name} must be finite`);
  return value;
}
function sourcePoints(points) {
  if (!Array.isArray(points) || points.length < 2) throw new RangeError("A stroke requires at least two points");
  const result = [];
  let length = 0;
  for (const point2 of points) {
    if (!point2 || typeof point2 !== "object") throw new TypeError("points must contain points");
    const copy = {
      x: finite2(point2.x, "point.x"),
      y: finite2(point2.y, "point.y"),
      pressure: finite2(point2.pressure ?? 1, "point.pressure")
    };
    if (copy.pressure < 0 || copy.pressure > 1) throw new RangeError("point.pressure must be in 0..1");
    const previous = result[result.length - 1];
    const step = previous ? Math.hypot(copy.x - previous.x, copy.y - previous.y) : 0;
    length += step;
    if (!Number.isFinite(length)) throw new RangeError("Path length must be finite");
    if (previous && step < EPSILON2) result[result.length - 1] = copy;
    else result.push(copy);
  }
  return result;
}
function tangent(previous, point2, next) {
  const ax = point2.x - previous.x, ay = point2.y - previous.y;
  const bx = next.x - point2.x, by = next.y - point2.y;
  const before = Math.sqrt(Math.hypot(ax, ay));
  const after = Math.sqrt(Math.hypot(bx, by));
  return {
    x: ax / before - (ax + bx) / (before + after) + bx / after,
    y: ay / before - (ay + by) / (before + after) + by / after
  };
}
function segments(points, smooth) {
  return points.slice(1).map((b, index) => {
    const a = points[index];
    const delta = { x: b.x - a.x, y: b.y - a.y };
    const knot = Math.sqrt(Math.hypot(delta.x, delta.y));
    const before = smooth && index > 0 ? tangent(points[index - 1], a, b) : void 0;
    const after = smooth && index + 2 < points.length ? tangent(a, b, points[index + 2]) : void 0;
    return {
      a,
      b,
      m0: before ? { x: before.x * knot, y: before.y * knot } : delta,
      m1: after ? { x: after.x * knot, y: after.y * knot } : delta
    };
  });
}
function evaluate(segment, t, smooth) {
  const { a, b, m0, m1 } = segment;
  const dx = b.x - a.x, dy = b.y - a.y;
  if (!smooth) return {
    x: a.x + dx * t,
    y: a.y + dy * t,
    pressure: a.pressure + (b.pressure - a.pressure) * t,
    dx,
    dy
  };
  const t2 = t * t, t3 = t2 * t;
  const position = 3 * t2 - 2 * t3;
  const left = t3 - 2 * t2 + t;
  const right = t3 - t2;
  const slope = 6 * t - 6 * t2;
  const leftSlope = 3 * t2 - 4 * t + 1;
  const rightSlope = 3 * t2 - 2 * t;
  const scale = Math.max(Math.abs(dx), Math.abs(dy), Math.abs(m0.x), Math.abs(m0.y), Math.abs(m1.x), Math.abs(m1.y));
  return {
    x: a.x + dx * position + m0.x * left + m1.x * right,
    y: a.y + dy * position + m0.y * left + m1.y * right,
    pressure: a.pressure + (b.pressure - a.pressure) * position,
    dx: dx / scale * slope + m0.x / scale * leftSlope + m1.x / scale * rightSlope,
    dy: dy / scale * slope + m0.y / scale * leftSlope + m1.y / scale * rightSlope
  };
}
function sampleStrokePath(points, options = {}) {
  const spacing = finite2(options.spacing ?? 2, "spacing");
  if (spacing <= 0) throw new RangeError("spacing must be positive");
  const smoothing = options.smoothing ?? "linear";
  if (smoothing !== "linear" && smoothing !== "catmull-rom") throw new RangeError("smoothing must be linear or catmull-rom");
  const source2 = sourcePoints(points);
  if (source2.length === 1) return [{ ...source2[0], distance: 0, nx: 0, ny: 1 }];
  const smooth = smoothing === "catmull-rom" && source2.length > 2;
  const curve = segments(source2, smooth);
  const divisions = smooth ? Math.max(1, Math.min(24, Math.floor(TABLE_BUDGET / curve.length))) : 1;
  const table = [{ distance: 0, segment: 0, t: 0 }];
  let total = 0;
  let previous = source2[0];
  for (let index = 0; index < curve.length; index++) {
    for (let step = 1; step <= divisions; step++) {
      const t = step / divisions;
      const point2 = evaluate(curve[index], t, smooth);
      total += Math.hypot(point2.x - previous.x, point2.y - previous.y);
      if (!Number.isFinite(total)) throw new RangeError("Interpolated path length must be finite");
      table.push({ distance: total, segment: index, t });
      previous = point2;
    }
  }
  const steps = Math.min(MAX_STEPS, Math.max(1, Math.ceil(total / spacing)));
  const result = [];
  let cursor = 1;
  for (let i = 0; i <= steps; i++) {
    const distance3 = total * (i / steps);
    while (cursor < table.length - 1 && table[cursor].distance < distance3) cursor++;
    const left = table[cursor - 1], right = table[cursor];
    const fraction = right.distance > left.distance ? (distance3 - left.distance) / (right.distance - left.distance) : 0;
    const low = left.segment === right.segment ? left.t : 0;
    const t = low + (right.t - low) * fraction;
    const segment = curve[right.segment];
    const point2 = evaluate(segment, t, smooth);
    if (!Number.isFinite(point2.x) || !Number.isFinite(point2.y)) throw new RangeError("Interpolated path coordinates must be finite");
    let dx = point2.dx, dy = point2.dy;
    let magnitude = Math.hypot(dx, dy);
    if (magnitude < EPSILON2) {
      dx = segment.b.x - segment.a.x;
      dy = segment.b.y - segment.a.y;
      magnitude = Math.hypot(dx, dy);
    }
    const endpoint = i === 0 ? source2[0] : i === steps ? source2[source2.length - 1] : void 0;
    result.push({
      x: endpoint?.x ?? point2.x,
      y: endpoint?.y ?? point2.y,
      pressure: endpoint?.pressure ?? Math.max(0, Math.min(1, point2.pressure)),
      distance: distance3,
      nx: -dy / magnitude,
      ny: dx / magnitude
    });
  }
  return result;
}

// src/perturbation.ts
var clamp = (value) => Math.max(0, Math.min(1, value));
var ease = (t) => t * t * t * (t * (t * 6 - 15) + 10);
function finite3(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new TypeError(`${name} must be finite`);
  return value;
}
function positive2(value, name) {
  if (finite3(value, name) <= 0) throw new RangeError(`${name} must be positive`);
  return value;
}
function bounded2(value, name) {
  if (finite3(value, name) < 0 || value > 1) throw new RangeError(`${name} must be in 0..1`);
  return value;
}
function seedValue2(seed2) {
  if (!Number.isSafeInteger(finite3(seed2, "seed"))) throw new RangeError("seed must be a safe integer");
  return seed2 >>> 0;
}
function optionsObject(options, fields11) {
  if (!options || typeof options !== "object" || Array.isArray(options)) throw new TypeError("options must be an object");
  for (const key of Object.keys(options)) if (!fields11.includes(key)) throw new RangeError(`Unsupported perturbation option: ${key}`);
}
function hash(seed2, lattice) {
  let value = (seed2 ^ Math.imul(lattice, 2654435761)) >>> 0;
  value = Math.imul(value ^ value >>> 16, 2146121005);
  value = Math.imul(value ^ value >>> 15, 2221713035);
  return ((value ^ value >>> 16) >>> 0) / 4294967296;
}
function createNoise1D(seed2) {
  const key = seedValue2(seed2);
  return (position) => {
    finite3(position, "noise position");
    if (Math.abs(position) > Number.MAX_SAFE_INTEGER - 1) throw new RangeError("noise position exceeds safe lattice range");
    const left = Math.floor(position), t = position - left;
    const a = (hash(key, left) * 2 - 1) * t;
    const b = (hash(key, left + 1) * 2 - 1) * (t - 1);
    return Math.max(-1, Math.min(1, 2 * (a + (b - a) * ease(t))));
  };
}
function varyPressure(base, variance, options = {}) {
  bounded2(base, "base pressure");
  bounded2(variance, "variance");
  optionsObject(options, ["seed", "at", "wavelength"]);
  const noise6 = createNoise1D(options.seed ?? 0), at3 = finite3(options.at ?? 0, "at");
  const wavelength = positive2(options.wavelength ?? 1, "wavelength");
  const position = at3 / wavelength;
  const value = 0.74 * noise6(position + 17.173) + 0.26 * noise6(position * 3.17 + 61.71);
  return clamp(base * (1 + variance * value));
}
function pathData(points) {
  if (!Array.isArray(points) || points.length < 2 || points.length > 1e5) throw new RangeError("A perturbation path needs 2..100000 points");
  const copies = points.map((point2) => {
    if (!point2 || typeof point2 !== "object") throw new TypeError("path must contain points");
    return {
      x: finite3(point2.x, "point.x"),
      y: finite3(point2.y, "point.y"),
      ...point2.pressure === void 0 ? {} : { pressure: bounded2(point2.pressure, "point.pressure") }
    };
  });
  const distances = [0];
  for (let i = 1; i < copies.length; i++) {
    const a = copies[i - 1], b = copies[i];
    distances.push(finite3(distances[i - 1] + Math.hypot(b.x - a.x, b.y - a.y), "path length"));
  }
  return { points: copies, distances, length: distances.at(-1) };
}
function freezePoints(points) {
  return Object.freeze(points.map((point2) => Object.freeze(point2)));
}
function jitterPath(points, intensity, options = {}) {
  if (finite3(intensity, "intensity") < 0) throw new RangeError("intensity must be nonnegative");
  optionsObject(options, ["seed", "wavelength", "tangentRatio", "preserveEndpoints"]);
  const key = seedValue2(options.seed ?? 0), wavelength = positive2(options.wavelength ?? 12, "wavelength");
  const tangentRatio = bounded2(options.tangentRatio ?? 0.15, "tangentRatio");
  const preserve = options.preserveEndpoints ?? true;
  if (typeof preserve !== "boolean") throw new TypeError("preserveEndpoints must be boolean");
  const source2 = pathData(points), noise6 = createNoise1D(key), tangentNoise = createNoise1D(key ^ 1374496523);
  const forward = [], backward = [];
  let direction;
  for (let i = 0; i < source2.points.length; i++) {
    if (i) {
      const a = source2.points[i - 1], b = source2.points[i], dx = b.x - a.x, dy = b.y - a.y, length = Math.hypot(dx, dy);
      if (length > 0) direction = { x: dx / length, y: dy / length };
    }
    backward.push(direction);
  }
  direction = void 0;
  for (let i = source2.points.length - 1; i >= 0; i--) {
    if (i + 1 < source2.points.length) {
      const a = source2.points[i], b = source2.points[i + 1], dx = b.x - a.x, dy = b.y - a.y, length = Math.hypot(dx, dy);
      if (length > 0) direction = { x: dx / length, y: dy / length };
    }
    forward[i] = direction;
  }
  return freezePoints(source2.points.map((point2, i) => {
    if (intensity === 0 || source2.length === 0 || preserve && (i === 0 || i === source2.points.length - 1)) return point2;
    const before = backward[i] ?? forward[i] ?? { x: 1, y: 0 }, after = forward[i] ?? backward[i] ?? before;
    const x = before.x + after.x, y = before.y + after.y, magnitude = Math.hypot(x, y);
    const tx = magnitude > 1e-9 ? x / magnitude : after.x, ty = magnitude > 1e-9 ? y / magnitude : after.y;
    const distance3 = source2.distances[i], at3 = distance3 / wavelength;
    const normal = 0.74 * noise6(at3 + 17.173) + 0.26 * noise6(at3 * 3.17 + 61.71);
    const tangent3 = tangentNoise(at3 * 0.83 + 29.37) * tangentRatio;
    const envelope = preserve ? ease(Math.min(1, distance3 / wavelength, (source2.length - distance3) / wavelength)) : 1;
    const scale = intensity * envelope / Math.max(1, Math.hypot(normal, tangent3));
    return {
      ...point2,
      x: finite3(point2.x + (-ty * normal + tx * tangent3) * scale, "perturbed x"),
      y: finite3(point2.y + (tx * normal + ty * tangent3) * scale, "perturbed y")
    };
  }));
}
function splitBristles(path5, count, options = {}) {
  if (!Number.isInteger(finite3(count, "count")) || count < 1 || count > 64) throw new RangeError("count must be an integer in 1..64");
  optionsObject(options, ["seed", "spread", "width", "opacity", "variance", "spacing", "dynamics", "lag", "release", "breakup"]);
  if (options.dynamics !== void 0 && options.dynamics !== "contact-lag-v1") throw new RangeError("Unknown split contact dynamics");
  if (options.dynamics === void 0 && [options.lag, options.release, options.breakup].some((value) => value !== void 0)) {
    throw new RangeError("lag, release and breakup require contact-lag-v1 dynamics");
  }
  const seed2 = seedValue2(options.seed ?? 0), width = positive2(options.width ?? 2, "width");
  const spread2 = finite3(options.spread ?? 12, "spread");
  if (spread2 < 0) throw new RangeError("spread must be nonnegative");
  const opacity = bounded2(options.opacity ?? 0.8, "opacity"), variance = bounded2(options.variance ?? 0.3, "variance");
  const spacing = positive2(options.spacing ?? 2, "spacing"), source2 = pathData(path5);
  if (options.dynamics === "contact-lag-v1") return splitLaggedContacts(source2, count, { ...options, seed: seed2, width, spread: spread2, opacity, variance, spacing });
  const zeroPositions = new Set(source2.points.flatMap((point2, i) => point2.pressure === 0 && source2.length > 0 ? [source2.distances[i] / source2.length] : []));
  const budget = Math.min(4092, Math.floor(1e5 / count) - 4) - zeroPositions.size;
  if (budget < 2) throw new RangeError("Too many pressure-lift anchors for the split source budget");
  const effectiveSpacing = Math.max(spacing, source2.length / budget);
  const samples = sampleStrokePath(source2.points, { spacing: effectiveSpacing });
  const total = samples.at(-1).distance, result = [];
  if (total === 0) throw new RangeError("A split bundle needs a path with nonzero length");
  const pointAt2 = (at3) => {
    const position = at3 * (samples.length - 1), index = Math.min(samples.length - 2, Math.floor(position)), t = position - index;
    const a = samples[index], b = samples[index + 1];
    const distance3 = at3 * total;
    let low = 0, high = source2.distances.length - 1;
    while (low < high) {
      const middle = low + high >>> 1;
      if (source2.distances[middle] < distance3) low = middle + 1;
      else high = middle;
    }
    const previous = Math.max(0, low - 1), span = source2.distances[low] - source2.distances[previous];
    const fraction = span > 0 ? (distance3 - source2.distances[previous]) / span : 1;
    const pressure = zeroPositions.has(at3) ? 0 : (source2.points[previous].pressure ?? 1) * (1 - fraction) + (source2.points[low].pressure ?? 1) * fraction;
    return {
      x: a.x + (b.x - a.x) * t,
      y: a.y + (b.y - a.y) * t,
      pressure,
      nx: a.nx + (b.nx - a.nx) * t,
      ny: a.ny + (b.ny - a.ny) * t
    };
  };
  for (let strand = 0; strand < count; strand++) {
    const rng = createRandom(seed2 ^ Math.imul(strand + 1, 2654435761));
    const noise6 = createNoise1D(seed2 ^ Math.imul(strand + 1, 1374496523));
    const center = strand === 0, side2 = strand % 2 ? -1 : 1;
    const rank = Math.ceil(strand / 2) / Math.max(1, Math.ceil((count - 1) / 2));
    const lateral = center ? 0 : side2 * spread2 * 0.5 * rank * (1 + (rng() * 2 - 1) * variance);
    const start = center ? 0 : rng() * 0.27, end = center ? 1 : 1 - rng() * 0.25;
    const gap = !center && rng() < 0.68, gapAt = 0.35 + rng() * 0.3, gapSize = 0.035 + rng() * 0.08;
    const ranges = gap ? [[start, gapAt - gapSize], [gapAt + gapSize, end]] : [[start, end]];
    const strandWidth = width * (center ? 1 : Math.max(0.08, Math.min(0.88, (0.38 + rng() * 0.28) * (1 + (rng() * 2 - 1) * variance))));
    const strandOpacity = opacity * (center ? 1 : Math.max(0.08, Math.min(0.94, (0.56 + rng() * 0.25) * (1 + (rng() * 2 - 1) * variance))));
    const tilt = (rng() * 2 - 1) * spread2 * 0.33;
    ranges.forEach(([from, to], part) => {
      const steps = Math.max(1, Math.ceil((to - from) * (samples.length - 1)));
      const positions = [.../* @__PURE__ */ new Set([
        ...Array.from({ length: steps + 1 }, (_, i) => from + (to - from) * (i / steps)),
        ...[...zeroPositions].filter((t) => t >= from && t <= to)
      ])].sort((a, b) => a - b);
      const points = positions.map((t) => {
        const u = (t - from) / (to - from), point2 = pointAt2(t);
        const gather = 0.12 + 0.88 * Math.pow(Math.max(0, 4 * t * (1 - t)), 0.72);
        const offset = lateral * gather + (center ? 0.025 : 0.13) * spread2 * noise6(t * 6.7 + 19.173) + tilt * (t - 0.5);
        const taper = center ? 1 : 0.12 + 0.88 * Math.pow(Math.max(0, 4 * u * (1 - u)), 0.6);
        const pressure = varyPressure(point2.pressure, variance, { seed: seed2 ^ strand, at: t, wavelength: 0.16 }) * taper;
        return { x: finite3(point2.x + point2.nx * offset, "bristle x"), y: finite3(point2.y + point2.ny * offset, "bristle y"), pressure };
      });
      result.push(Object.freeze({
        id: `bristle-${strand}${gap ? `-part-${part}` : ""}`,
        points: freezePoints(points),
        width: finite3(strandWidth, "bristle width"),
        opacity: clamp(strandOpacity)
      }));
    });
  }
  if (result.reduce((sum, item) => sum + item.points.length, 0) > 1e5) throw new RangeError("Split source exceeds the point budget");
  return Object.freeze(result);
}
function splitLaggedContacts(source2, count, options) {
  const { seed: seed2, width, spread: spread2, opacity, variance, spacing } = options;
  const lag = finite3(options.lag ?? spread2 * 0.85, "lag");
  if (lag < 0) throw new RangeError("lag must be nonnegative");
  const release = bounded2(options.release ?? 1, "release"), breakup = bounded2(options.breakup ?? 0.65, "breakup");
  if (source2.length === 0) throw new RangeError("A split bundle needs a path with nonzero length");
  const lifts = [...new Set(source2.points.flatMap((p, i) => p.pressure === 0 ? [source2.distances[i] / source2.length] : []))];
  const liftSet = new Set(lifts);
  const anchors = source2.points.length <= 128 ? source2.distances.map((d) => d / source2.length) : [];
  const budget = Math.min(4080, Math.floor(99e3 / count) - 24) - lifts.length - anchors.length;
  if (budget < 2) throw new RangeError("Too many pressure-lift anchors for the split source budget");
  const sampled = sampleStrokePath(source2.points, { spacing: Math.max(spacing, source2.length / budget) });
  const total = sampled.at(-1).distance;
  const at3 = (t) => {
    const distance3 = Math.max(0, Math.min(total, t * total));
    let low = 0, high = sampled.length - 1;
    while (low < high) {
      const middle = low + high >>> 1;
      if (sampled[middle].distance < distance3) low = middle + 1;
      else high = middle;
    }
    const a = sampled[Math.max(0, low - 1)], b = sampled[low], u = b.distance === a.distance ? 1 : (distance3 - a.distance) / (b.distance - a.distance);
    const nx = a.nx * (1 - u) + b.nx * u, ny = a.ny * (1 - u) + b.ny * u, magnitude = Math.hypot(nx, ny) || 1;
    low = 0;
    high = source2.points.length - 1;
    while (low < high) {
      const middle = low + high >>> 1;
      if (source2.distances[middle] < distance3) low = middle + 1;
      else high = middle;
    }
    const previous = Math.max(0, low - 1), span = source2.distances[low] - source2.distances[previous];
    const fraction = span === 0 ? 1 : (distance3 - source2.distances[previous]) / span;
    const pressure = liftSet.has(t) ? 0 : (source2.points[previous].pressure ?? 1) * (1 - fraction) + (source2.points[low].pressure ?? 1) * fraction;
    return {
      x: source2.points[previous].x * (1 - fraction) + source2.points[low].x * fraction,
      y: source2.points[previous].y * (1 - fraction) + source2.points[low].y * fraction,
      nx: nx / magnitude,
      ny: ny / magnitude,
      pressure
    };
  };
  const result = [];
  for (let strand = 0; strand < count; strand++) {
    const random = createRandom(seed2 ^ Math.imul(strand + 1, 2654435761));
    const noise6 = createNoise1D(seed2 ^ Math.imul(strand + 1, 1374496523));
    const center = strand === 0, side2 = strand % 2 ? -1 : 1;
    const rank = Math.ceil(strand / 2) / Math.max(1, Math.ceil((count - 1) / 2));
    const lateral = center ? 0 : side2 * spread2 * 0.5 * rank * (0.8 + random() * 0.35);
    const from = center ? 0 : 0.025 + random() * 0.19, to = center ? 1 : 0.79 + random() * 0.18;
    const memory = center ? 0 : lag * (0.35 + rank * 0.65) * (0.65 + random() * 0.5) / total;
    const drift = center ? 0 : (random() - 0.5) * spread2 * (0.16 + variance * 0.34);
    const strandWidth = width * (center ? 1 : (0.24 + random() * 0.43) * (1 - rank * 0.22));
    const strandOpacity = opacity * (center ? 1 : 0.27 + random() * 0.39);
    const holes = [];
    if (!center && breakup > 0) for (let gap = 0; gap < 3; gap++) {
      const middle = 0.2 + gap * 0.2 + (random() - 0.5) * 0.11;
      const half = (9e-3 + random() * 0.035) * breakup;
      if (random() < breakup) holes.push({ from: Math.max(from, middle - half), to: Math.min(to, middle + half) });
    }
    holes.sort((a, b) => a.from - b.from);
    const ranges = [];
    let cursor = from;
    for (const hole of holes) {
      if (hole.to <= cursor || hole.from >= to) continue;
      if (hole.from > cursor) ranges.push({ from: cursor, to: hole.from });
      cursor = Math.max(cursor, hole.to);
    }
    if (cursor < to) ranges.push({ from: cursor, to });
    ranges.forEach((range4, part) => {
      const steps = Math.max(1, Math.ceil((range4.to - range4.from) * (sampled.length - 1)));
      const positions = [.../* @__PURE__ */ new Set([
        ...Array.from({ length: steps + 1 }, (_, i) => range4.from + (range4.to - range4.from) * i / steps),
        ...[...lifts, ...anchors].filter((t) => t >= range4.from && t <= range4.to)
      ])].sort((a, b) => a - b);
      const points = positions.map((t) => {
        const point2 = at3(t), history = at3(Math.max(0, t - memory));
        const mix4 = center ? 0 : 0.7;
        const x = point2.nx * (1 - mix4) + history.nx * mix4, y = point2.ny * (1 - mix4) + history.ny * mix4;
        const length = Math.hypot(x, y), nx = length > 1e-8 ? x / length : point2.nx, ny = length > 1e-8 ? y / length : point2.ny;
        const u = (t - from) / (to - from), section = (t - range4.from) / (range4.to - range4.from);
        const gathering = center ? 0 : Math.pow(point2.pressure, 0.7) * (1 - release + release * (0.12 + 0.88 * ease(Math.min(1, (1 - u) / 0.25))));
        const offset = (lateral + drift * (u - 0.35) + spread2 * 0.055 * variance * noise6(t * 7.3 + 17.11)) * gathering;
        const tip = center ? 1 : Math.pow(Math.max(0, Math.min(1, section / 0.1, (1 - section) / 0.16)), 0.6);
        const pressure = center ? point2.pressure : varyPressure(
          point2.pressure,
          variance * 0.6,
          { seed: seed2 ^ strand, at: t, wavelength: 0.13 }
        ) * tip;
        return { x: finite3(point2.x + nx * offset, "bristle x"), y: finite3(point2.y + ny * offset, "bristle y"), pressure };
      });
      result.push(Object.freeze({
        id: `bristle-${strand}${ranges.length > 1 ? `-part-${part}` : ""}`,
        points: freezePoints(points),
        width: finite3(strandWidth, "bristle width"),
        opacity: clamp(strandOpacity)
      }));
    });
  }
  if (result.reduce((sum, item) => sum + item.points.length, 0) > 1e5) throw new RangeError("Split source exceeds the point budget");
  return Object.freeze(result);
}

// src/natural.ts
function finite4(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new TypeError(`${name} must be finite`);
  return value;
}
function unit(value, name) {
  if (finite4(value, name) < 0 || value > 1) throw new RangeError(`${name} must be in 0..1`);
  return value;
}
function seedValue3(seed2) {
  if (!Number.isSafeInteger(finite4(seed2, "seed"))) throw new RangeError("seed must be a safe integer");
  return seed2 >>> 0;
}
function coordinate(value) {
  if (Math.abs(finite4(value, "noise coordinate")) > Number.MAX_SAFE_INTEGER - 1) throw new RangeError("Noise coordinate exceeds the safe lattice");
  return value;
}
var ease2 = (t) => t * t * t * (t * (t * 6 - 15) + 10);
function hash2(seed2, x, y) {
  let n = (seed2 ^ Math.imul(x, 2654435761) ^ Math.imul(y, 2246822519)) >>> 0;
  n = Math.imul(n ^ n >>> 16, 2146121005);
  n = Math.imul(n ^ n >>> 15, 2221713035);
  return (n ^ n >>> 16) >>> 0;
}
function gradient(h, x, y) {
  switch (h & 7) {
    case 0:
      return x;
    case 1:
      return -x;
    case 2:
      return y;
    case 3:
      return -y;
    case 4:
      return (x + y) * Math.SQRT1_2;
    case 5:
      return (x - y) * Math.SQRT1_2;
    case 6:
      return (-x + y) * Math.SQRT1_2;
    default:
      return (-x - y) * Math.SQRT1_2;
  }
}
function noise2D(x, y, seed2) {
  const ix = Math.floor(x), iy = Math.floor(y), tx = x - ix, ty = y - iy, u = ease2(tx), v = ease2(ty);
  const a = gradient(hash2(seed2, ix, iy), tx, ty), b = gradient(hash2(seed2, ix + 1, iy), tx - 1, ty);
  const c = gradient(hash2(seed2, ix, iy + 1), tx, ty - 1), d = gradient(hash2(seed2, ix + 1, iy + 1), tx - 1, ty - 1);
  return Math.max(-1, Math.min(1, ((a + (b - a) * u) * (1 - v) + (c + (d - c) * u) * v) * Math.SQRT2));
}
function getNoise1D(x, seed2 = 0) {
  return createNoise1D(seed2)(x);
}
function getNoise2D(x, y, seed2 = 0) {
  return noise2D(coordinate(x), coordinate(y), seedValue3(seed2));
}
function getFractalNoise2D(x, y, seed2 = 0, octaves = 4) {
  coordinate(x);
  coordinate(y);
  const key = seedValue3(seed2);
  if (!Number.isInteger(octaves) || octaves < 1 || octaves > 8) throw new RangeError("octaves must be in 1..8");
  let value = 0, weight = 0, amplitude = 1, frequency = 1;
  for (let octave = 0; octave < octaves; octave++) {
    value += amplitude * noise2D(coordinate(x * frequency), coordinate(y * frequency), key ^ Math.imul(octave, 1374496523));
    weight += amplitude;
    amplitude *= 0.5;
    frequency *= 2;
  }
  return value / weight;
}
function accumulateEdge(alpha, thickness) {
  unit(alpha, "alpha");
  unit(thickness, "thickness");
  if (thickness === 0 || alpha <= 0 || alpha >= thickness) return 0;
  const t = alpha / thickness;
  return Math.min(1, 16 * t * t * (1 - t) * (1 - t));
}
function poissonDiskSampling(width, height, r, options = {}) {
  for (const [name, value] of [["width", width], ["height", height], ["r", r]]) {
    if (finite4(value, name) <= 0) throw new RangeError(`${name} must be positive`);
  }
  if (!options || typeof options !== "object" || Array.isArray(options)) throw new TypeError("options must be an object");
  for (const key of Object.keys(options)) if (!["seed", "attempts", "maxPoints"].includes(key)) throw new RangeError(`Unsupported sampling option: ${key}`);
  const seed2 = seedValue3(options.seed ?? 0), attempts = options.attempts ?? 30, maximum = options.maxPoints ?? 4096;
  if (!Number.isInteger(attempts) || attempts < 1 || attempts > 64) throw new RangeError("attempts must be in 1..64");
  if (!Number.isInteger(maximum) || maximum < 1 || maximum > 1e5) throw new RangeError("maxPoints must be in 1..100000");
  const cell = r * Math.SQRT1_2;
  const columns = Math.ceil(width / cell), rows = Math.ceil(height / cell);
  if (cell === 0 || !Number.isSafeInteger(columns) || !Number.isSafeInteger(rows) || columns > Number.MAX_SAFE_INTEGER - 4 || rows > Number.MAX_SAFE_INTEGER - 4) throw new RangeError("Sampling grid exceeds safe coordinates");
  const rng = createRandom(seed2), points = [], active = [], grid = /* @__PURE__ */ new Map();
  const keyAt = (x, y) => `${x},${y}`;
  const insert = (point2) => {
    const index = points.length, key = keyAt(Math.floor(point2.x / cell), Math.floor(point2.y / cell));
    points.push(Object.freeze(point2));
    active.push(index);
    const indices = grid.get(key) ?? [];
    indices.push(index);
    grid.set(key, indices);
  };
  insert({ x: rng() * width, y: rng() * height });
  while (active.length && points.length < maximum) {
    const activeIndex = Math.floor(rng() * active.length), center = points[active[activeIndex]];
    let accepted = false;
    for (let attempt = 0; attempt < attempts; attempt++) {
      const angle = rng() * Math.PI * 2, radius = r * Math.sqrt(1 + 3 * rng());
      const point2 = { x: center.x + Math.cos(angle) * radius, y: center.y + Math.sin(angle) * radius };
      if (!(point2.x >= 0 && point2.x < width && point2.y >= 0 && point2.y < height)) continue;
      const cx = Math.floor(point2.x / cell), cy = Math.floor(point2.y / cell);
      let separated = true;
      for (let dy = -2; dy <= 2 && separated; dy++) for (let dx = -2; dx <= 2 && separated; dx++) {
        for (const index of grid.get(keyAt(cx + dx, cy + dy)) ?? []) {
          const other = points[index];
          if (Math.hypot(point2.x - other.x, point2.y - other.y) < r) {
            separated = false;
            break;
          }
        }
      }
      if (separated) {
        insert(point2);
        accepted = true;
        break;
      }
    }
    if (!accepted) {
      active[activeIndex] = active[active.length - 1];
      active.pop();
    }
  }
  return Object.freeze(points);
}

// src/composition.ts
function record(value, name) {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new TypeError(`${name} must be an object`);
  return value;
}
function text2(value, name) {
  if (typeof value !== "string" || !value.trim()) throw new TypeError(`${name} must be a nonempty string`);
  return value;
}
function number(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new TypeError(`${name} must be finite`);
  return value;
}
function marksOf(source2) {
  let value = source2;
  if (value && typeof value === "object" && !Array.isArray(value) && "result" in value) value = value.result;
  if (Array.isArray(value)) return value;
  const input = record(value, "composition source");
  if (input.kind === "stroke" || input.kind === "wash") return [value];
  if ("marks" in input) {
    if (input.version !== 1) throw new RangeError("Unsupported composition scene version");
    number(input.width, "source.width");
    number(input.height, "source.height");
    number(input.seed, "source.seed");
    text2(input.background, "source.background");
    createInkScene(input);
    if (!Array.isArray(input.marks)) throw new TypeError("source.marks must be an array");
    return input.marks;
  }
  throw new TypeError("Composition accepts ordinary marks or scenes; ink/water processes use their own renderer");
}
function normalizedMark(value) {
  const mark2 = record(value, "composition mark");
  text2(mark2.id, "mark.id");
  text2(mark2.ink, "mark.ink");
  for (const field of ["opacity", "seed", "start", "duration"]) number(mark2[field], "mark." + field);
  if (mark2.kind === "stroke") {
    for (const field of ["width", "dryness", "tipAngle"]) number(mark2[field], "stroke." + field);
    if (mark2.nib !== "round" && mark2.nib !== "flat") throw new RangeError("stroke.nib must be round or flat");
    return value;
  }
  if (mark2.kind === "wash") {
    number(mark2.roughness, "wash.roughness");
    number(mark2.passes, "wash.passes");
    return value;
  }
  throw new RangeError("Unknown composition mark kind");
}
function composeInkScene(sources, options) {
  if (!Array.isArray(sources)) throw new TypeError("Composition sources must be an array");
  const builder = createInkScene(options), namespaces = /* @__PURE__ */ new Set();
  for (const entry of sources) {
    const checked = record(entry, "composition entry");
    for (const key of Object.keys(checked)) if (!["namespace", "source"].includes(key)) throw new RangeError(`Unsupported composition entry field: ${key}`);
    const namespace = text2(checked.namespace, "namespace");
    if (namespaces.has(namespace)) throw new RangeError(`Duplicate composition namespace: ${namespace}`);
    namespaces.add(namespace);
    for (const input of marksOf(entry.source)) {
      const mark2 = normalizedMark(input);
      const id2 = `${namespace.length}:${namespace}/${mark2.id.length}:${mark2.id}`;
      if (mark2.kind === "stroke") builder.stroke(mark2.points, { ...mark2, id: id2 });
      else builder.wash(mark2.outline, { ...mark2, id: id2 });
    }
  }
  return builder.snapshot();
}

// src/brush-gestures.ts
var MAX_CURVE_POINTS = 16384;
var MAX_STATIONS = 2048;
var mix = (a, b, t) => a + (b - a) * t;
var clamp2 = (value) => Math.max(0, Math.min(1, value));
var ease3 = (t) => t * t * (3 - 2 * t);
var lerpPoint = (a, b, t) => ({ x: mix(a.x, b.x, t), y: mix(a.y, b.y, t), pressure: mix(a.pressure, b.pressure, t) });
function measure(points) {
  const distances = [0];
  for (let i = 1; i < points.length; i++) {
    const a = points[i - 1], b = points[i];
    const distance3 = distances[i - 1] + Math.hypot(b.x - a.x, b.y - a.y);
    if (!Number.isFinite(distance3) || distance3 <= distances[i - 1]) throw new RangeError("Local brush distances exceed finite coordinate precision");
    distances.push(distance3);
  }
  return distances;
}
function compact(points) {
  const result = [];
  for (const point2 of points) {
    if (![point2.x, point2.y, point2.pressure].every(Number.isFinite)) throw new RangeError("Local brush coordinates must be finite");
    const previous = result.at(-1);
    if (previous && previous.x === point2.x && previous.y === point2.y) result[result.length - 1] = point2;
    else result.push(point2);
  }
  return result;
}
function at(points, distances, distance3) {
  let low = 1, high = points.length - 1;
  while (low < high) {
    const middle = low + high >>> 1;
    if (distances[middle] < distance3) low = middle + 1;
    else high = middle;
  }
  const a = points[low - 1], b = points[low];
  const length = distances[low] - distances[low - 1];
  const t = clamp2((distance3 - distances[low - 1]) / length);
  return {
    ...t === 0 ? a : t === 1 ? b : lerpPoint(a, b, t),
    distance: distance3,
    dx: (b.x - a.x) / length,
    dy: (b.y - a.y) / length
  };
}
function tangent2(previous, point2, next) {
  const ax = point2.x - previous.x, ay = point2.y - previous.y, bx = next.x - point2.x, by = next.y - point2.y;
  const before = Math.sqrt(Math.hypot(ax, ay)), after = Math.sqrt(Math.hypot(bx, by));
  return {
    x: ax / before - (ax + bx) / (before + after) + bx / after,
    y: ay / before - (ay + by) / (before + after) + by / after
  };
}
function flattenCurve(source2) {
  if (source2.length < 3) return [...source2];
  const divisions = Math.max(1, Math.min(24, Math.floor((MAX_CURVE_POINTS - 1) / (source2.length - 1))));
  const result = [source2[0]];
  for (let i = 0; i < source2.length - 1; i++) {
    const a = source2[i], b = source2[i + 1], dx = b.x - a.x, dy = b.y - a.y;
    const knot = Math.sqrt(Math.hypot(dx, dy));
    const left = i > 0 ? tangent2(source2[i - 1], a, b) : void 0;
    const right = i + 2 < source2.length ? tangent2(a, b, source2[i + 2]) : void 0;
    const m0 = left ? { x: left.x * knot, y: left.y * knot } : { x: dx, y: dy };
    const m1 = right ? { x: right.x * knot, y: right.y * knot } : { x: dx, y: dy };
    for (let step = 1; step <= divisions; step++) {
      if (step === divisions) {
        result.push(b);
        continue;
      }
      const t = step / divisions, position = ease3(t), l = t * t * t - 2 * t * t + t, r = t * t * t - t * t;
      result.push({
        x: a.x + dx * position + m0.x * l + m1.x * r,
        y: a.y + dy * position + m0.y * l + m1.y * r,
        pressure: mix(a.pressure, b.pressure, position)
      });
    }
  }
  return compact(result);
}
function corners(source2, options) {
  if (options.turn === "preserve") return options.smoothing === "catmull-rom" ? flattenCurve(source2) : [...source2];
  const result = [source2[0]];
  const divisionsLimit = Math.max(2, Math.min(16, Math.floor((MAX_CURVE_POINTS - 2) / Math.max(1, source2.length - 2)) - 1));
  for (let i = 1; i < source2.length - 1; i++) {
    const a = source2[i - 1], b = source2[i], c = source2[i + 1];
    const before = Math.hypot(b.x - a.x, b.y - a.y), after = Math.hypot(c.x - b.x, c.y - b.y);
    const dot = (b.x - a.x) / before * ((c.x - b.x) / after) + (b.y - a.y) / before * ((c.y - b.y) / after);
    const reach = Math.min(before * 0.28, after * 0.28, options.width * 1.1) * options.strength;
    if (dot > 0.995 || dot < -0.96 || reach === 0) {
      result.push(b);
      continue;
    }
    const entry = lerpPoint(b, a, reach / before), exit = lerpPoint(b, c, reach / after);
    result.push(entry);
    if (options.turn === "angular") {
      const shoulder = 1 - 0.22 * options.strength;
      result[result.length - 1] = { ...entry, pressure: entry.pressure * shoulder };
      result.push(
        { ...b, pressure: b.pressure + b.pressure * (1 - b.pressure) * 0.22 * options.strength },
        { ...exit, pressure: exit.pressure * shoulder }
      );
    } else {
      const requested = Math.max(2, Math.min(divisionsLimit, Math.ceil(reach / Math.max(0.5, options.width * 0.05))));
      const divisions = requested - requested % 2;
      const locations = /* @__PURE__ */ new Set([0.5, ...Array.from({ length: divisions }, (_, step) => (step + 1) / divisions)]);
      for (const t of [...locations].sort((a2, b2) => a2 - b2)) {
        const u = 1 - t;
        result.push({
          x: entry.x * u * u + 2 * b.x * u * t + exit.x * t * t,
          y: entry.y * u * u + 2 * b.y * u * t + exit.y * t * t,
          pressure: t <= 0.5 ? mix(entry.pressure, b.pressure, ease3(t * 2)) : mix(b.pressure, exit.pressure, ease3(t * 2 - 1))
        });
      }
    }
  }
  result.push(source2.at(-1));
  return compact(result);
}
function noise(seed2, position) {
  const hash13 = (index2) => {
    let value = (seed2 ^ Math.imul(index2, 2654435761)) >>> 0;
    value = Math.imul(value ^ value >>> 16, 2146121005);
    value = Math.imul(value ^ value >>> 15, 2221713035);
    return ((value ^ value >>> 16) >>> 0) / 4294967296;
  };
  const index = Math.floor(position);
  return mix(hash13(index), hash13(index + 1), ease3(position - index));
}
function modulate(points, options) {
  if (options.strength === 0 || options.pressureProfile === "preserve" && options.rhythm === "continuous" && options.drag === "forward") return [...points];
  const distances = measure(points), total = distances.at(-1);
  const steps = Math.max(2, Math.min(MAX_STATIONS, Math.ceil(total / Math.max(1, options.width * 0.34))));
  const locations = new Set(distances);
  for (let i = 0; i <= steps; i++) locations.add(total * (i / steps));
  const cycleLength = Math.max(options.width * 1.8, total / 128);
  return [...locations].sort((a, b) => a - b).map((distance3) => {
    const station3 = at(points, distances, distance3), t = distance3 / total, edge = t === 0 || t === 1 ? 0 : Math.sin(Math.PI * t);
    const cycle = distance3 / cycleLength;
    let pressure = station3.pressure, tangentOffset = 0, normalOffset = 0;
    if (options.pressureProfile === "lift-press") pressure *= 1 - options.strength * (1 - (0.2 + 0.8 * Math.pow(Math.sin(Math.PI * t), 0.72)));
    if (options.rhythm === "hesitant") {
      pressure *= 1 - options.strength * 0.46 * noise(options.seed ^ 1298231915, cycle * 2.4);
      normalOffset += (noise(options.seed, cycle * 1.7) - 0.5) * options.width * 0.12 * options.strength * edge;
    }
    if (options.drag === "reverse") {
      tangentOffset -= Math.pow(Math.sin(cycle * Math.PI), 2) * options.width * 0.2 * options.strength * edge;
      normalOffset += (noise(options.seed ^ 5399926, cycle * 3.1) - 0.5) * options.width * 0.2 * options.strength * edge;
      pressure *= 1 - options.strength * (0.1 + 0.25 * noise(options.seed ^ 11, cycle * 4));
    }
    return {
      x: station3.x + station3.dx * tangentOffset - station3.dy * normalOffset,
      y: station3.y + station3.dy * tangentOffset + station3.dx * normalOffset,
      pressure: clamp2(pressure)
    };
  });
}
function endpointGeometry(points, options) {
  let path5 = [...points];
  if (options.strength === 0) return path5;
  if (options.entry === "exposed" || options.finish === "open" || options.finish === "return") {
    const distances = measure(path5), total = distances.at(-1);
    const entryReach = Math.min(options.width * 1.55, total * 0.24) * options.strength;
    const finishReach = Math.min(options.width * (options.finish === "return" ? 0.82 : 1.7), total * 0.24) * options.strength;
    const locations = new Set(distances);
    for (let i = 0; i <= 16; i++) {
      if (options.entry === "exposed") locations.add(entryReach * i / 16);
      if (options.finish === "open" || options.finish === "return") locations.add(total - finishReach * i / 16);
    }
    path5 = [...locations].sort((a, b) => a - b).map((distance3) => {
      const station3 = at(path5, distances, distance3);
      const inFactor = options.entry === "exposed" ? mix(1, ease3(clamp2(distance3 / entryReach)), options.strength) : 1;
      const remaining = ease3(clamp2((total - distance3) / finishReach));
      const outFactor = options.finish === "open" ? mix(1, remaining, options.strength) : options.finish === "return" ? mix(1, 0.035 + 0.965 * remaining, options.strength) : 1;
      return { x: station3.x, y: station3.y, pressure: station3.pressure * inFactor * outFactor };
    });
  }
  if (options.entry === "concealed") {
    const a = path5[0], b = path5[1], length = Math.hypot(b.x - a.x, b.y - a.y), total = measure(path5).at(-1);
    const dx = (b.x - a.x) / length, dy = (b.y - a.y) / length;
    const reach = Math.min(options.width * 0.8, total * 0.12) * options.strength;
    const p1 = { x: a.x - dx * reach + -dy * reach * 0.22, y: a.y - dy * reach + dx * reach * 0.22 };
    const p2 = { x: a.x - dx * reach * 0.7, y: a.y - dy * reach * 0.7 };
    const prefix2 = [];
    for (let i = 0; i < 17; i++) {
      const t = i / 16, u = 1 - t;
      prefix2.push({
        x: a.x * (u * u * u + t * t * t) + 3 * p1.x * u * u * t + 3 * p2.x * u * t * t,
        y: a.y * (u * u * u + t * t * t) + 3 * p1.y * u * u * t + 3 * p2.y * u * t * t,
        pressure: a.pressure * mix(1 - 0.96 * options.strength, 1, ease3(t))
      });
    }
    path5 = [...prefix2, ...path5.slice(1)];
  }
  if (options.finish === "return") {
    const b = path5.at(-1), a = path5.at(-2), length = Math.hypot(b.x - a.x, b.y - a.y), total = measure(path5).at(-1);
    const dx = (b.x - a.x) / length, dy = (b.y - a.y) / length;
    const reach = Math.min(options.width * 0.45, total * 0.08) * options.strength;
    const control = { x: b.x - dx * reach * 0.32 - dy * reach * 0.15, y: b.y - dy * reach * 0.32 + dx * reach * 0.15 };
    const end = { x: b.x - dx * reach, y: b.y - dy * reach };
    for (let i = 1; i <= 16; i++) {
      const t = i / 16, u = 1 - t;
      path5.push({
        x: b.x * u * u + 2 * control.x * u * t + end.x * t * t,
        y: b.y * u * u + 2 * control.y * u * t + end.y * t * t,
        pressure: b.pressure * mix(1, 1 - ease3(t), options.strength)
      });
    }
  }
  return compact(path5);
}
function compileLocalBrushGeometry(source2, options) {
  return endpointGeometry(compact(modulate(corners(source2, options), options)), options);
}

// src/brushwork.ts
var MAX_SOURCE_POINTS = 4096;
var MAX_STATIONS2 = 2048;
var mix2 = (a, b, t) => a + (b - a) * t;
function choice(value, name, choices) {
  if (!choices.includes(value)) throw new RangeError(`${name} must be ${choices.join(", ")}`);
  return value;
}
function noise2(seed2, position) {
  const hash13 = (index2) => {
    let value = (seed2 ^ Math.imul(index2, 2654435761)) >>> 0;
    value = Math.imul(value ^ value >>> 16, 2146121005);
    value = Math.imul(value ^ value >>> 15, 2221713035);
    return ((value ^ value >>> 16) >>> 0) / 4294967296;
  };
  const index = Math.floor(position), t = position - index;
  return mix2(hash13(index), hash13(index + 1), t * t * (3 - 2 * t));
}
function unique(points) {
  const result = [];
  for (const point2 of points) {
    const previous = result.at(-1), copy = { x: point2.x, y: point2.y, pressure: point2.pressure ?? 1 };
    if (previous && point2.x === previous.x && point2.y === previous.y) result[result.length - 1] = copy;
    else result.push(copy);
  }
  return result;
}
function measure2(points) {
  const distances = [0];
  for (let i = 1; i < points.length; i++) {
    const a = points[i - 1], b = points[i];
    const distance3 = distances[i - 1] + Math.hypot(b.x - a.x, b.y - a.y);
    if (distance3 <= distances[i - 1]) throw new RangeError("Brushwork segment distances exceed coordinate precision");
    distances.push(distance3);
  }
  return distances;
}
function stationAt(points, distances, distance3) {
  let low = 1, high = distances.length - 1;
  while (low < high) {
    const middle = low + high >>> 1;
    if (distances[middle] < distance3) low = middle + 1;
    else high = middle;
  }
  const segment = low;
  const a = points[segment - 1], b = points[segment];
  const length = distances[segment] - distances[segment - 1];
  const t = Math.max(0, Math.min(1, (distance3 - distances[segment - 1]) / length));
  return {
    x: t === 0 ? a.x : t === 1 ? b.x : mix2(a.x, b.x, t),
    y: t === 0 ? a.y : t === 1 ? b.y : mix2(a.y, b.y, t),
    pressure: t === 0 ? a.pressure : t === 1 ? b.pressure : mix2(a.pressure, b.pressure, t),
    distance: distance3,
    dx: (b.x - a.x) / length,
    dy: (b.y - a.y) / length
  };
}
function createBrushStroke(points, options = {}) {
  const {
    axis = "center",
    entry = "preserve",
    finish: finish2 = "preserve",
    pressureProfile = "preserve",
    turn = "preserve",
    rhythm = "continuous",
    drag = "forward",
    strength = 1,
    gestureModel = "legacy",
    ...strokeOptions
  } = options;
  choice(gestureModel, "gestureModel", ["legacy", "local-v1"]);
  choice(axis, "axis", ["center", "side"]);
  choice(entry, "entry", ["preserve", "exposed", "concealed"]);
  choice(finish2, "finish", ["preserve", "open", "return"]);
  choice(pressureProfile, "pressureProfile", ["preserve", "lift-press"]);
  choice(turn, "turn", ["preserve", "round", "angular"]);
  choice(rhythm, "rhythm", ["continuous", "hesitant"]);
  choice(drag, "drag", ["forward", "reverse"]);
  if (typeof strength !== "number" || !Number.isFinite(strength) || strength < 0 || strength > 1) {
    throw new RangeError("strength must be finite and in 0..1");
  }
  if (!Array.isArray(points) || points.length > MAX_SOURCE_POINTS) throw new RangeError("A brushwork path supports at most 4096 source points");
  const validated2 = createInkScene({ width: 1, height: 1 }).stroke(points, strokeOptions);
  const source2 = unique(validated2.points), distances = measure2(source2), total = distances.at(-1);
  const first = source2[0], second = source2[1];
  const firstAngle = Math.atan2(second.y - first.y, second.x - first.x);
  const style = {
    ...validated2,
    width: strokeOptions.width ?? (axis === "side" ? 14 : 8),
    nib: strokeOptions.nib ?? (axis === "side" ? "flat" : "round"),
    tipAngle: strokeOptions.tipAngle ?? (axis === "side" ? firstAngle + Math.PI * 0.2 : 0),
    dryness: strokeOptions.dryness ?? (drag === "reverse" ? 0.64 : 0.25),
    ...turn === "round" ? { smoothing: "catmull-rom" } : turn === "angular" ? { smoothing: "linear" } : {}
  };
  const width = style.width;
  if (gestureModel === "local-v1") {
    const path6 = compileLocalBrushGeometry(source2, {
      entry,
      finish: finish2,
      turn,
      pressureProfile,
      rhythm,
      drag,
      strength,
      width,
      seed: validated2.seed,
      smoothing: strokeOptions.smoothing ?? "linear"
    });
    return createInkScene({ width: 1, height: 1 }).stroke(path6, { ...style, smoothing: "linear" });
  }
  const requiresStations = pressureProfile !== "preserve" || rhythm === "hesitant" || drag === "reverse" || turn === "angular";
  let path5;
  if (requiresStations && strength > 0) {
    const steps = Math.max(2, Math.min(MAX_STATIONS2, Math.ceil(total / Math.max(1, width * 0.34))));
    const locations = new Set(distances);
    for (let i = 0; i <= steps; i++) locations.add(total * (i / steps));
    const corners2 = [];
    if (turn === "angular") for (let i = 1; i < source2.length - 1; i++) {
      const a = source2[i - 1], b = source2[i], c = source2[i + 1];
      const before = distances[i] - distances[i - 1], after = distances[i + 1] - distances[i];
      const dot = (b.x - a.x) / before * ((c.x - b.x) / after) + (b.y - a.y) / before * ((c.y - b.y) / after);
      if (dot > 0.985) continue;
      const reach = Math.min(before, after, width) * 0.35;
      corners2.push({ distance: distances[i], reach });
      locations.add(distances[i] - reach);
      locations.add(distances[i] + reach);
    }
    const cycleLength = Math.max(width * 1.8, total / 128);
    path5 = [...locations].sort((a, b) => a - b).map((distance3) => {
      const sample = stationAt(source2, distances, distance3), t = distance3 / total;
      let pressure = sample.pressure;
      if (pressureProfile === "lift-press") pressure *= 1 - strength * (1 - (0.2 + 0.8 * Math.pow(Math.sin(Math.PI * t), 0.72)));
      const edge = t === 0 || t === 1 ? 0 : Math.sin(Math.PI * t);
      const cycle = distance3 / cycleLength;
      let tangentOffset = 0, normalOffset = 0;
      if (rhythm === "hesitant") {
        const contact = noise2(validated2.seed ^ 1298231915, cycle * 2.4);
        pressure *= 1 - strength * 0.46 * contact;
        normalOffset += (noise2(validated2.seed, cycle * 1.7) - 0.5) * width * 0.12 * strength * edge;
      }
      if (drag === "reverse") {
        tangentOffset -= Math.pow(Math.sin(cycle * Math.PI), 2) * width * 0.2 * strength * edge;
        normalOffset += (noise2(validated2.seed ^ 5399926, cycle * 3.1) - 0.5) * width * 0.2 * strength * edge;
        pressure *= 1 - strength * (0.1 + 0.25 * noise2(validated2.seed ^ 11, cycle * 4));
      }
      for (const corner of corners2) {
        const relative = Math.abs(distance3 - corner.distance) / corner.reach;
        if (relative <= 1) {
          pressure *= 1 - 0.28 * strength * Math.pow(Math.sin(relative * Math.PI / 2), 2);
          pressure += pressure * (1 - pressure) * 0.24 * strength * (1 - relative);
        }
      }
      return {
        x: sample.x + sample.dx * tangentOffset - sample.dy * normalOffset,
        y: sample.y + sample.dy * tangentOffset + sample.dx * normalOffset,
        pressure: Math.max(0, Math.min(1, pressure))
      };
    });
  } else path5 = source2.map((point2) => ({ ...point2 }));
  if (entry !== "preserve" && strength > 0) {
    const a = path5[0], sourceLength = distances[1];
    const dx = (second.x - first.x) / sourceLength, dy = (second.y - first.y) / sourceLength;
    const reach = Math.min(width * 0.55, sourceLength * 0.28, total * 0.06) * strength;
    let skip = 1;
    while (skip < path5.length - 1 && Math.hypot(path5[skip].x - a.x, path5[skip].y - a.y) < reach) skip++;
    const b = path5[skip], length = Math.hypot(b.x - a.x, b.y - a.y);
    const lead = { x: a.x + dx * reach, y: a.y + dy * reach, pressure: mix2(a.pressure, b.pressure, Math.min(1, reach / length)) };
    if (entry === "exposed") path5 = [{ ...a, pressure: a.pressure * (1 - 0.98 * strength) }, lead, ...path5.slice(skip)];
    else path5 = [
      { ...a, pressure: a.pressure * (1 - 0.88 * strength) },
      { x: a.x - dx * reach, y: a.y - dy * reach, pressure: a.pressure * 0.76 },
      { x: a.x - dx * reach * 0.65 - dy * reach * 0.3, y: a.y - dy * reach * 0.65 + dx * reach * 0.3, pressure: a.pressure },
      lead,
      ...path5.slice(skip)
    ];
  }
  if (finish2 !== "preserve" && strength > 0) {
    const b = path5.at(-1), sourceEnd = source2.at(-1), sourceBefore = source2.at(-2);
    const sourceLength = Math.hypot(sourceEnd.x - sourceBefore.x, sourceEnd.y - sourceBefore.y);
    const dx = (sourceEnd.x - sourceBefore.x) / sourceLength, dy = (sourceEnd.y - sourceBefore.y) / sourceLength;
    const reach = Math.min(width * 0.62, sourceLength * 0.28, total * 0.06) * strength;
    let keep = path5.length - 2;
    while (keep > 0 && Math.hypot(path5[keep].x - b.x, path5[keep].y - b.y) < reach) keep--;
    const a = path5[keep], length = Math.hypot(b.x - a.x, b.y - a.y);
    if (finish2 === "open") path5 = [
      ...path5.slice(0, keep + 1),
      { x: b.x - dx * reach, y: b.y - dy * reach, pressure: mix2(b.pressure, a.pressure, Math.min(1, reach / length)) },
      { ...b, pressure: b.pressure * (1 - 0.98 * strength) }
    ];
    else path5 = [
      ...path5,
      { x: b.x - dx * reach * 0.3 - dy * reach * 0.18, y: b.y - dy * reach * 0.3 + dx * reach * 0.18, pressure: b.pressure * 0.9 },
      { x: b.x - dx * reach, y: b.y - dy * reach, pressure: b.pressure * (1 - 0.92 * strength) }
    ];
  }
  return createInkScene({ width: 1, height: 1 }).stroke(path5, style);
}

// src/brush-document.ts
var GENERATOR = "ink-brush-contact-v1";
var LOCAL_GENERATOR = "ink-brush-local-gestures-v1";
var generatorFor = (options) => options?.gestureModel === "local-v1" ? LOCAL_GENERATOR : GENERATOR;
var supportedOptions = /* @__PURE__ */ new Set([
  "id",
  "width",
  "ink",
  "opacity",
  "dryness",
  "smoothing",
  "seed",
  "clip",
  "start",
  "duration",
  "axis",
  "entry",
  "finish",
  "pressureProfile",
  "turn",
  "rhythm",
  "drag",
  "strength",
  "controls",
  "gestureModel"
]);
function assertOptions(options) {
  if (!options || typeof options !== "object" || Array.isArray(options)) throw new TypeError("Brush program options must be an object");
  for (const key of Object.keys(options)) {
    if (!supportedOptions.has(key)) throw new RangeError(`Unsupported brush program option: ${key}`);
  }
  for (const key of ["nib", "tipAngle", "brush"]) {
    if (key in options) throw new RangeError(`Brush programs use contact controls instead of ${key}`);
  }
}
function contactControls(controls, axis, dryness) {
  const defaults3 = { pressure: 1, side: axis === "side" ? 1 : 0, angle: Math.PI / 2, dryness, inkLoad: 1 };
  const input = copyStrokeBrush({ version: 1, controls }).controls;
  const first = input[0], last = input.at(-1);
  const middle = input.filter((control) => control.at > 0 && control.at < 1);
  return copyStrokeBrush({ version: 1, controls: [
    { at: 0, ...defaults3, ...first?.at === 0 ? first : {} },
    ...middle,
    { at: 1, ...defaults3, ...last?.at === 1 ? last : {} }
  ] });
}
function prepare(points, options) {
  assertOptions(options);
  const { controls = [], ...gestures } = options;
  const ownedControls = copyStrokeBrush({ version: 1, controls }).controls;
  const authored = createInkScene({ width: 1, height: 1 }).stroke(points, {
    ...gestures,
    width: options.width ?? 24,
    dryness: options.dryness ?? 0.25,
    nib: "round",
    tipAngle: 0
  });
  const canonical = Object.freeze({
    id: authored.id,
    width: authored.width,
    ink: authored.ink,
    opacity: authored.opacity,
    dryness: authored.dryness,
    smoothing: options.smoothing ?? "linear",
    seed: authored.seed,
    start: authored.start,
    duration: authored.duration,
    ...authored.clip === void 0 ? {} : { clip: authored.clip },
    axis: options.axis ?? "center",
    entry: options.entry ?? "preserve",
    finish: options.finish ?? "preserve",
    pressureProfile: options.pressureProfile ?? "preserve",
    turn: options.turn ?? "preserve",
    rhythm: options.rhythm ?? "continuous",
    drag: options.drag ?? "forward",
    strength: options.strength ?? 1,
    ...options.gestureModel === void 0 ? {} : { gestureModel: options.gestureModel },
    controls: ownedControls
  });
  const { controls: _controls, ...canonicalGestures } = canonical;
  const geometry = createBrushStroke(authored.points, { ...canonicalGestures, nib: "round", tipAngle: 0 });
  const result = createInkScene({ width: 1, height: 1 }).stroke(geometry.points, {
    ...geometry,
    brush: contactControls(ownedControls, canonical.axis, authored.dryness)
  });
  return { points: authored.points, options: canonical, result };
}
function assertRecipe(recipe) {
  if (!recipe || typeof recipe !== "object" || recipe.version !== 1) throw new RangeError("Unsupported brush recipe version");
  if (recipe.generator !== GENERATOR && recipe.generator !== LOCAL_GENERATOR) throw new RangeError("Unsupported brush generator version");
  if (recipe.generator !== generatorFor(recipe.options)) throw new RangeError("Brush generator version does not match gesture model");
}
function createBrushDocument(points, options = {}) {
  const prepared = prepare(points, options);
  const recipe = Object.freeze({
    version: 1,
    generator: generatorFor(prepared.options),
    points: prepared.points,
    options: prepared.options
  });
  return Object.freeze({ version: 1, recipe, result: prepared.result });
}
function compileBrushRecipe(recipe) {
  assertRecipe(recipe);
  return prepare(recipe.points, recipe.options).result;
}
function reviseBrushDocument(document, patch) {
  if (!document || typeof document !== "object" || document.version !== 1) throw new RangeError("Unsupported brush document version");
  assertRecipe(document.recipe);
  if (!patch || typeof patch !== "object" || Array.isArray(patch)) throw new TypeError("Brush document patch must be an object");
  for (const key of Object.keys(patch)) {
    if (key !== "points" && key !== "options") throw new RangeError(`Unsupported brush document patch: ${key}`);
  }
  if (patch.options !== void 0) assertOptions(patch.options);
  return createBrushDocument(patch.points === void 0 ? document.recipe.points : patch.points, { ...document.recipe.options, ...patch.options });
}

// src/stroke-group-document.ts
var programFields = /* @__PURE__ */ new Set(["width", "height", "seed", "background", "ink", "strokeWidth", "dryness", "opacity"]);
var strokeFields = /* @__PURE__ */ new Set(["id", "points", "options"]);
var brushFields = /* @__PURE__ */ new Set([
  "width",
  "ink",
  "opacity",
  "dryness",
  "smoothing",
  "clip",
  "start",
  "duration",
  "axis",
  "entry",
  "finish",
  "pressureProfile",
  "turn",
  "rhythm",
  "drag",
  "strength",
  "controls",
  "gestureModel"
]);
function fields(value, allowed, name) {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new TypeError(`${name} must be an object`);
  for (const [key, item] of Object.entries(value)) {
    if (!allowed.has(key)) throw new RangeError(`Unsupported ${name} field: ${key}`);
    if (item === null) throw new TypeError(`${name}.${key} cannot be null`);
  }
}
function text3(value, name) {
  if (typeof value !== "string" || !value.trim()) throw new TypeError(`${name} must be a nonempty string`);
}
function colour(value) {
  if (typeof value !== "string" || !/^#[0-9a-f]{6}$/i.test(value)) throw new RangeError("Group colours must be #RRGGBB");
  return value.toLowerCase();
}
function hash3(value) {
  let result = 2166136261;
  for (let i = 0; i < value.length; i++) result = Math.imul(result ^ value.charCodeAt(i), 16777619);
  return result >>> 0;
}
function validateParents(groups) {
  const lookup = new Map(groups.map((group) => [group.id, group.parentId]));
  const finished = /* @__PURE__ */ new Set();
  for (const group of groups) {
    const visiting = /* @__PURE__ */ new Set();
    let id2 = group.id;
    while (id2 !== void 0 && !finished.has(id2)) {
      if (!lookup.has(id2)) throw new RangeError(`Unknown parent group: ${id2}`);
      if (visiting.has(id2)) throw new RangeError("Group parents must be acyclic");
      visiting.add(id2);
      id2 = lookup.get(id2);
    }
    for (const item of visiting) finished.add(item);
  }
}
function createStrokeGroupDocument(groups, options) {
  fields(options, programFields, "stroke group option");
  const builder = createInkScene({
    width: options.width,
    height: options.height,
    seed: options.seed ?? 1,
    background: colour(options.background ?? "#f5f2e9")
  });
  const seed2 = builder.snapshot().seed;
  createBrushDocument([{ x: 0, y: 0 }, { x: 1, y: 0 }], {
    width: options.strokeWidth ?? 3,
    ink: colour(options.ink ?? "#252820"),
    dryness: options.dryness ?? 0.35,
    opacity: options.opacity ?? 0.8
  });
  if (!Array.isArray(groups) || groups.length > 512) throw new RangeError("Stroke group documents support at most 512 groups");
  let count = 0;
  const ids = /* @__PURE__ */ new Set();
  for (const group of groups) {
    fields(group, /* @__PURE__ */ new Set(["id", "role", "parentId", "strokes"]), "stroke group");
    text3(group.id, "group.id");
    if (ids.has(group.id)) throw new RangeError(`Duplicate stroke group id: ${group.id}`);
    ids.add(group.id);
    if (group.parentId !== void 0) text3(group.parentId, "group.parentId");
    if (group.role !== void 0 && !["structure", "mark"].includes(group.role)) throw new RangeError("Unsupported group role");
    if (!Array.isArray(group.strokes) || group.strokes.length < 1) throw new RangeError("A stroke group requires strokes");
    count += group.strokes.length;
    if (count > 512) throw new RangeError("Stroke group documents support at most 512 strokes");
  }
  validateParents(groups);
  const authored = groups.map((group) => {
    const strokeIds = /* @__PURE__ */ new Set();
    const strokes = group.strokes.map((stroke) => {
      fields(stroke, strokeFields, "group stroke");
      text3(stroke.id, "stroke.id");
      if (strokeIds.has(stroke.id)) throw new RangeError(`Duplicate stroke id in group ${group.id}: ${stroke.id}`);
      strokeIds.add(stroke.id);
      if (!Array.isArray(stroke.points) || stroke.points.length < 2 || stroke.points.length > 4096) throw new RangeError("Group paths support 2..4096 points");
      for (const point2 of stroke.points) fields(point2, /* @__PURE__ */ new Set(["x", "y", "pressure"]), "group point");
      if (stroke.options !== void 0) fields(stroke.options, brushFields, "group stroke option");
      if (stroke.options?.clip !== void 0) {
        if (!Array.isArray(stroke.options.clip) || stroke.options.clip.length > 4096) throw new RangeError("Group clips support at most 4096 points");
        for (const point2 of stroke.options.clip) fields(point2, /* @__PURE__ */ new Set(["x", "y"]), "group clip point");
      }
      if (stroke.options?.controls !== void 0) {
        if (!Array.isArray(stroke.options.controls)) throw new TypeError("Group controls must be an array");
        for (const control of stroke.options.controls) fields(
          control,
          /* @__PURE__ */ new Set(["at", "pressure", "side", "angle", "dryness", "inkLoad"]),
          "group control"
        );
      }
      const overrides = Object.fromEntries(Object.entries(stroke.options ?? {}).filter(([, value]) => value !== void 0));
      const id2 = `${group.id.length}:${group.id}/${stroke.id.length}:${stroke.id}`;
      const brush = createBrushDocument(stroke.points, {
        width: options.strokeWidth ?? 3,
        dryness: options.dryness ?? 0.35,
        opacity: options.opacity ?? 0.8,
        ink: colour(options.ink ?? "#252820"),
        gestureModel: "local-v1",
        ...overrides,
        id: id2,
        seed: (seed2 ^ hash3(id2)) >>> 0
      });
      const sparse = Object.fromEntries(Object.keys(overrides).map((key) => [
        key,
        brush.recipe.options[key]
      ]));
      if (sparse.ink !== void 0) sparse.ink = colour(sparse.ink);
      builder.stroke(brush.result.points, brush.result);
      return Object.freeze({
        id: stroke.id,
        points: brush.recipe.points,
        ...stroke.options === void 0 ? {} : { options: Object.freeze(sparse) }
      });
    });
    return Object.freeze({
      id: group.id,
      ...group.role === void 0 ? {} : { role: group.role },
      ...group.parentId === void 0 ? {} : { parentId: group.parentId },
      strokes: Object.freeze(strokes)
    });
  });
  const savedOptions = Object.fromEntries(Object.entries(options).filter(([, value]) => value !== void 0).map(([key, value]) => [key, key === "ink" || key === "background" ? colour(value) : value]));
  const recipe = Object.freeze({
    version: 1,
    generator: "ink-stroke-groups-v1",
    groups: Object.freeze(authored),
    options: Object.freeze(savedOptions)
  });
  return Object.freeze({ version: 1, recipe, result: builder.snapshot() });
}
function assertRecipe2(recipe) {
  fields(recipe, /* @__PURE__ */ new Set(["version", "generator", "groups", "options"]), "stroke group recipe");
  if (recipe.version !== 1 || recipe.generator !== "ink-stroke-groups-v1") throw new RangeError("Unsupported stroke group recipe version or generator");
}
function compileStrokeGroupRecipe(recipe) {
  assertRecipe2(recipe);
  return createStrokeGroupDocument(recipe.groups, recipe.options).result;
}
function reviseStrokeGroupDocument(document, patch) {
  fields(document, /* @__PURE__ */ new Set(["version", "recipe", "result"]), "stroke group document");
  if (document.version !== 1) throw new RangeError("Unsupported stroke group document version");
  assertRecipe2(document.recipe);
  fields(patch, /* @__PURE__ */ new Set(["groups", "options"]), "stroke group patch");
  if (patch.options !== void 0) fields(patch.options, programFields, "stroke group option");
  return createStrokeGroupDocument(patch.groups ?? document.recipe.groups, { ...document.recipe.options, ...patch.options });
}

// src/brush-contact.ts
function sampleBrushContact(mark2, options = {}) {
  if (!Number.isFinite(mark2.width) || mark2.width <= 0) throw new RangeError("stroke.width must be positive");
  if (!Number.isFinite(mark2.dryness) || mark2.dryness < 0 || mark2.dryness > 1) throw new RangeError("stroke.dryness must be in 0..1");
  const brush = copyStrokeBrush(mark2.brush ?? { version: 1, controls: [] });
  const sampled = sampleStrokePath(mark2.points, { spacing: options.spacing ?? Math.max(0.65, Math.min(2, mark2.width * 0.05)), smoothing: mark2.smoothing ?? "linear" });
  const total = sampled.at(-1).distance;
  const positionAt = (distance3) => {
    let low = 0, high = sampled.length - 1;
    while (low < high) {
      const middle = low + high >>> 1;
      if (sampled[middle].distance < distance3) low = middle + 1;
      else high = middle;
    }
    if (low === 0) return sampled[0];
    const a = sampled[low - 1], b = sampled[low];
    const fraction = (distance3 - a.distance) / (b.distance - a.distance);
    const nx = a.nx * (1 - fraction) + b.nx * fraction, ny = a.ny * (1 - fraction) + b.ny * fraction;
    const magnitude = Math.hypot(nx, ny);
    return {
      x: a.x * (1 - fraction) + b.x * fraction,
      y: a.y * (1 - fraction) + b.y * fraction,
      pressure: a.pressure * (1 - fraction) + b.pressure * fraction,
      distance: distance3,
      nx: magnitude > 1e-8 ? nx / magnitude : b.nx,
      ny: magnitude > 1e-8 ? ny / magnitude : b.ny
    };
  };
  const anchored = new Map(sampled.map((sample) => [sample.distance, sample]));
  for (const control of brush.controls) {
    const distance3 = total * control.at;
    if (!anchored.has(distance3)) anchored.set(distance3, positionAt(distance3));
  }
  const path5 = [...anchored.values()].sort((a, b) => a.distance - b.distance);
  return path5.map((sample) => {
    const state = brushStateAt(
      brush,
      total === 0 ? 0 : sample.distance / total,
      { pressure: 1, side: 0, angle: Math.PI / 2, dryness: mark2.dryness, inkLoad: 1 }
    );
    const pressure = sample.pressure * state.pressure;
    const reach = Math.min(total * 0.04, mark2.width * 0.35);
    const before = positionAt(Math.max(0, sample.distance - reach));
    const after = positionAt(Math.min(total, sample.distance + reach));
    const dx = after.x - before.x, dy = after.y - before.y, magnitude = Math.hypot(dx, dy);
    const nx = magnitude > 1e-8 ? -dy / magnitude : sample.nx, ny = magnitude > 1e-8 ? dx / magnitude : sample.ny;
    const across = Math.sin(state.angle);
    const halfWidth2 = mark2.width * 0.5 * Math.pow(pressure, 0.72) * (1 + state.side * 0.48 * Math.abs(across));
    const offset = halfWidth2 * state.side * 0.66 * across;
    const centerX = sample.x + nx * offset, centerY = sample.y + ny * offset;
    if (![
      centerX,
      centerY,
      halfWidth2,
      centerX + nx * halfWidth2,
      centerY + ny * halfWidth2,
      centerX - nx * halfWidth2,
      centerY - ny * halfWidth2
    ].every(Number.isFinite)) throw new RangeError("Brush contact coordinates exceed finite range");
    return {
      ...sample,
      nx,
      ny,
      pressure,
      centerX,
      centerY,
      halfWidth: halfWidth2,
      side: state.side,
      angle: state.angle,
      dryness: state.dryness,
      inkLoad: state.inkLoad,
      leftX: centerX + nx * halfWidth2,
      leftY: centerY + ny * halfWidth2,
      rightX: centerX - nx * halfWidth2,
      rightY: centerY - ny * halfWidth2
    };
  });
}

// src/brush-depletion.ts
var surplus = 2;
var wick = 10;
function tuftInkLoad(requested, delivered, offset) {
  return Math.max(0, delivered - 2 * (requested - delivered) * offset * offset);
}
function depleteBrushInk(samples, width, model = "uniform") {
  let demand = 0, previous = 0;
  return samples.map((sample, index) => {
    const contact = sample.halfWidth / width * 2 * sample.inkLoad;
    if (index && previous + contact > 0) {
      const step = (sample.distance - samples[index - 1].distance) / width;
      demand += step * (previous + contact) * 0.5;
    }
    previous = contact;
    const u = Math.max(0, demand - surplus) / wick;
    const flow = model === "core" ? 1 / Math.sqrt(1 + 2 * u) : Math.exp(-u);
    const reserve = (Math.max(0, surplus - demand) + wick * flow) / (surplus + wick);
    return {
      ...sample,
      reserve,
      inkLoad: sample.inkLoad * flow,
      dryness: sample.dryness + (1 - sample.dryness) * 0.32 * (1 - flow)
    };
  });
}

// src/brush-rebound.ts
function reboundHalfWidths(samples, width) {
  let lag = 0;
  return samples.map(({ halfWidth: halfWidth2, distance: distance3 }, i) => {
    const previous = samples[i - 1];
    if (!previous || halfWidth2 === 0) {
      lag = -halfWidth2;
      return halfWidth2;
    }
    const step = (distance3 - previous.distance) / (width * 0.82);
    const ramp2 = step === 0 ? 1 : -Math.expm1(-step) / step;
    lag = lag * Math.exp(-step) + (previous.halfWidth - halfWidth2) * ramp2;
    const limit = halfWidth2 * 0.25;
    return lag > 0 && limit > 0 ? halfWidth2 + limit * Math.tanh(lag / limit) : halfWidth2;
  });
}

// src/refine-brush.ts
var clamp3 = (v) => Math.min(1, Math.max(0, v));
function cushionPeak(samples, width) {
  const spread2 = reboundHalfWidths(samples, width);
  function relax(direction) {
    const result = new Array(samples.length);
    for (let i = direction === 1 ? 0 : samples.length - 1; samples[i]; i += direction) {
      const p = samples[i], prev = samples[i - direction];
      const h = spread2[i];
      if (!prev || !h || !prev.halfWidth) {
        result[i] = h;
        continue;
      }
      const step = Math.abs(p.distance - prev.distance) / (width * 0.14);
      const slope = step ? -Math.expm1(-step) / step : 1;
      const a = spread2[i - direction];
      result[i] = h + (a - h) * slope + (result[i - direction] - a) * Math.exp(-step);
    }
    return result;
  }
  const forward = relax(1), reverse = relax(-1);
  return spread2.map((h, i) => {
    if (!i || i === spread2.length - 1 || !h) return h;
    const target = (forward[i] + reverse[i]) / 2;
    return h + Math.max(-0.16 * h, Math.min(0.16 * h, target - h));
  });
}
function seatTufts(points, body, width) {
  const distances = points.map((p, i) => {
    const core = body[i];
    const offset = (p.x - core.x) * p.nx + (p.y - core.y) * p.ny;
    const edge = offset > 0 ? core.left : core.right;
    const gap = Math.abs(offset) - edge - (offset > 0 ? p.right : p.left);
    return edge > 0 && gap > 0 && p.left + p.right > 1e-8 ? Math.sign(offset) * gap : 0;
  });
  const result = points.slice();
  for (let i = 0; i < points.length; ) {
    if (!distances[i]) {
      i++;
      continue;
    }
    const first = i;
    while (i < points.length && distances[i] * distances[first] > 0) i++;
    const span = points[i - 1].distance - points[first].distance;
    const pull = clamp3((1.1 - span / width) / 0.5);
    const end = points.at(-1).distance;
    for (let j = first; j < i; j++) {
      const p = points[j];
      const tip = body.at(-1);
      const fade = !tip.left && !tip.right ? clamp3((end - p.distance) / (0.85 * width)) : 1;
      const scale = pull + (1 - pull) * fade;
      const shift = distances[j] * pull;
      if (scale !== 1 || shift) result[j] = {
        ...p,
        x: p.x - p.nx * shift,
        y: p.y - p.ny * shift,
        left: p.left * scale,
        right: p.right * scale
      };
    }
  }
  return result;
}
function brokenContact(contact, dryness, shared, local) {
  const dry = clamp3((dryness - 0.48) / 0.28);
  return contact + dry * ((shared - 0.5) * 0.32 + (local - 0.5) * 0.12);
}
function feedBrushCore(requested, supplied) {
  if (!supplied.some((s, i) => s.inkLoad < requested[i].inkLoad)) return supplied;
  let held = 0;
  return supplied.map((s, i) => {
    const before = supplied[i - 1] ?? s, after = supplied[i + 1] ?? s;
    const area = s.halfWidth * (after.distance - before.distance);
    if (!area || !s.inkLoad) return s;
    const cap = requested[i].inkLoad;
    const deficit = cap - s.inkLoad;
    const deposit = s.inkLoad * 0.065 * clamp3((s.pressure - 0.65) / 0.35) * clamp3(1 - deficit / 0.12);
    const release = Math.min(held / area, deficit * 0.35, held / (held + s.halfWidth ** 2 * 4) * deficit);
    held += (deposit - release) * area;
    const inkLoad = s.inkLoad - deposit + release;
    return { ...s, inkLoad, dryness: requested[i].dryness + (1 - requested[i].dryness) * 0.32 * (1 - inkLoad / cap) };
  });
}

// src/tuft-cohesion.ts
function cohereTuft(points, body, active, width) {
  let root = -Infinity;
  return points.map((p, i) => {
    const wet = body[i];
    const center = (p.x - wet.x) * p.nx + (p.y - wet.y) * p.ny;
    const edge = center < 0 ? wet.right : wet.left;
    const gap = Math.abs(center) - (center < 0 ? p.left : p.right) - edge;
    const touching = p.left + p.right > 1e-8;
    if (!active[i] || edge <= 0 || gap <= 0) {
      root = -Infinity;
      return p;
    }
    const previous = points[i - 1];
    if (touching && (!previous || previous.left + previous.right <= 1e-8)) root = p.distance;
    const next = points[i + 1];
    const cap = !touching && next && next.left + next.right > 1e-8 && active[i + 1];
    const travel = cap ? 0 : p.distance - root;
    const t = Math.max(0, (travel - width * 0.16) / (width * 0.52 + 3 * gap));
    if (t >= 1) return p;
    const overlap = Math.min(gap, edge * 0.25, width * 0.015);
    const shift = Math.sign(center) * (gap + overlap) * (1 - t * t * (3 - 2 * t));
    return { ...p, x: p.x - p.nx * shift, y: p.y - p.ny * shift };
  });
}

// src/brush-mixing.ts
function exchangeInk(widths, loads) {
  if (widths.length !== loads.length || widths.some((w) => !Number.isFinite(w) || w <= 0) || loads.some((v) => !Number.isFinite(v) || v < 0 || v > 1)) {
    throw new RangeError("Expected positive tuft widths and matching loads in 0..1");
  }
  const next = loads.slice();
  for (let i = 1; i < loads.length; i++) {
    const left = widths[i - 1], right = widths[i];
    const flux = 0.25 * Math.min(left, right) * (loads[i] - loads[i - 1]);
    next[i - 1] = next[i - 1] + flux / left;
    next[i] = next[i] - flux / right;
  }
  return next;
}
function edgeSpread(radius, wetReach, oppositeReach) {
  return Math.max(0, Math.min(radius * 0.85, wetReach - radius, oppositeReach + radius));
}

// src/brush-twist.ts
function ramp(t) {
  const x = Math.min(1, Math.max(0, t));
  return x * x * (3 - 2 * x);
}
function twistFrame(mode2, progress) {
  const turn = mode2 === "fixed" ? 0 : ramp((progress - 0.18) / 0.25);
  const undo = mode2 === "return" ? ramp((progress - 0.57) / 0.25) : 0;
  const phase = turn - undo;
  if (phase === 0) return { across: 1, depth: 0 };
  if (phase === 1) return { across: -1, depth: 0 };
  return { across: Math.cos(Math.PI * phase), depth: Math.sin(Math.PI * phase) };
}
function twistTuft(offset, group, seedPhase) {
  const depth = (seedPhase + group * 0.61803398875) % 1 * 2 - 1;
  const load = 0.06 + 0.94 * ((1 + offset) * 0.5) ** 2;
  return { depth, load };
}
function projectTuft(u, depth, frame2) {
  const v = depth * Math.sqrt(Math.max(0, 1 - u * u));
  return u * frame2.across + v * frame2.depth;
}

// src/canvas-contact.ts
var cache = /* @__PURE__ */ new WeakMap();
var clamp4 = (value, low = 0, high = 1) => Math.max(low, Math.min(high, value));
function hash4(seed2, index, channel) {
  let value = ((seed2 | 0) ^ Math.imul(index | 0, 2654435761) ^ Math.imul(channel, 2246822519)) >>> 0;
  value = Math.imul(value ^ value >>> 16, 2146121005);
  value = Math.imul(value ^ value >>> 15, 2221713035);
  return ((value ^ value >>> 16) >>> 0) / 4294967296;
}
function noise3(seed2, at3, channel) {
  const index = Math.floor(at3), t = at3 - index, eased = t * t * (3 - 2 * t);
  return hash4(seed2, index, channel) * (1 - eased) + hash4(seed2, index + 1, channel) * eased;
}
function split(points, alpha) {
  const result = [];
  let run = [], previous;
  for (const point2 of points) {
    if (point2.left + point2.right > 1e-8) {
      if (run.length === 0 && previous) run.push(previous);
      run.push(point2);
    } else if (run.length) {
      run.push(point2);
      result.push({ alpha, points: run });
      run = [];
    }
    previous = point2;
  }
  if (run.length) result.push({ alpha, points: run });
  return result;
}
function releaseFilaments(mark2, samples) {
  const last = samples.at(-1), length = last.distance;
  if (mark2.width < 8 || length < Math.max(24, mark2.width * 6) || last.pressure > 0.08 || last.inkLoad <= 0.15 || mark2.opacity === 0) return [];
  const station3 = (distance3) => {
    let low = 0, high = samples.length - 1;
    while (low < high) {
      const middle = low + high >>> 1;
      if (samples[middle].distance < distance3) low = middle + 1;
      else high = middle;
    }
    return samples[low];
  };
  const lookback = Math.min(length * 0.4, Math.max(mark2.width * 3, length * 0.18));
  const release = samples.filter((sample) => sample.distance >= length - lookback);
  const peak = Math.max(...release.map((sample) => sample.pressure));
  if (peak < 0.15 || last.pressure > peak * 0.28 || peak - last.pressure < 0.12) return [];
  const tail = release.filter((sample) => sample.distance >= length - Math.min(lookback * 0.3, mark2.width * 0.45));
  if (tail.some((sample, index) => index > 0 && sample.pressure > tail[index - 1].pressure + 0.012)) return [];
  const before = samples[Math.max(0, samples.length - 3)];
  const dx = last.x - before.x, dy = last.y - before.y, magnitude = Math.hypot(dx, dy);
  const approachStart = station3(length - lookback), approachEnd = station3(length - lookback * 0.45);
  const ax = approachEnd.x - approachStart.x, ay = approachEnd.y - approachStart.y, approachLength = Math.hypot(ax, ay);
  if (magnitude < 1e-8 || approachLength < 1e-8 || (dx * ax + dy * ay) / (magnitude * approachLength) < 0.65) return [];
  const tx = dx / magnitude, ty = dy / magnitude, nx = -ty, ny = tx;
  const revealReach = Math.min(3, mark2.width * 0.08, length * 0.012);
  const anchor = station3(length - revealReach);
  if (anchor.inkLoad <= 0.15) return [];
  const count = 1 + (hash4(mark2.seed, 0, 1100) > 0.76 ? 1 : 0), result = [];
  for (let fiber = 0; fiber < count; fiber++) {
    const extension = Math.min(7, mark2.width * 0.2, length * 0.015) * (0.35 + hash4(mark2.seed, fiber, 1101) * 0.65);
    const side2 = hash4(mark2.seed, fiber, 1102) * 2 - 1;
    const sway = Math.min(1, mark2.width * 0.03) * side2;
    const rootOffset = Math.min(0.65, anchor.halfWidth * 0.35) * side2;
    const startX = anchor.centerX + nx * rootOffset, startY = anchor.centerY + ny * rootOffset;
    const endX = last.x + tx * extension + nx * sway, endY = last.y + ty * extension + ny * sway;
    const controlX = last.x + tx * extension * 0.2 - nx * sway * 0.3;
    const controlY = last.y + ty * extension * 0.2 - ny * sway * 0.3;
    const points = Array.from({ length: 9 }, (_, index) => {
      const t = index / 8, u = 1 - t;
      const vx = 2 * (controlX - startX) * u + 2 * (endX - controlX) * t;
      const vy = 2 * (controlY - startY) * u + 2 * (endY - controlY) * t;
      const speed = Math.hypot(vx, vy), radius = Math.min(0.22, Math.max(0.1, mark2.width * 45e-4)) * Math.pow(u, 1.5);
      return {
        x: startX * u * u + 2 * controlX * u * t + endX * t * t,
        y: startY * u * u + 2 * controlY * u * t + endY * t * t,
        nx: speed > 1e-8 ? -vy / speed : nx,
        ny: speed > 1e-8 ? vx / speed : ny,
        left: radius,
        right: radius,
        distance: length - revealReach + t * revealReach
      };
    });
    result.push({ points, alpha: mark2.opacity * Math.min(last.inkLoad, anchor.inkLoad) * (0.065 + hash4(mark2.seed, fiber, 1103) * 0.045) });
  }
  return result;
}
function releaseHalfWidths(samples, width) {
  const reach = width * 0.35;
  let spread2 = 0;
  return samples.map(({ halfWidth: halfWidth2, distance: distance3 }, i) => {
    if (i === 0 || halfWidth2 === 0 || spread2 <= halfWidth2) {
      spread2 = halfWidth2;
    } else {
      const ds = distance3 - samples[i - 1].distance;
      spread2 = Math.min(1.25 * halfWidth2, halfWidth2 + (spread2 - halfWidth2) * Math.exp(-ds / reach));
    }
    return spread2;
  });
}
function dipLoad(mode2, midpoint, halfSpan) {
  const bias = midpoint * (3 - midpoint * midpoint - halfSpan * halfSpan) / 2;
  const strength = mode2 === "even" ? 0 : mode2 === "positive" ? 0.48 : -0.48;
  return 0.5 + strength * bias;
}
function tuftOffset(u, progress, shift, spread2) {
  const wrapped = u * (0.52 + 0.15 * u * u);
  if (!spread2) return wrapped;
  const t = progress - shift;
  const part = clamp4((Math.min(t, 1 - t) - 0.18) / 0.27);
  if (part === 1) return u;
  return wrapped + (u - wrapped) * part * part * (3 - 2 * part);
}
function tuftPhase(group, count, progress, shift, reach) {
  const rank = Math.min(group, count - 1 - group);
  if (rank > 1 || reach <= 0) return Infinity;
  const side2 = group < count / 2 ? -1 : 1;
  const peak = 0.5 + side2 * 0.11 + shift + rank * 0.02;
  const span = Math.min(0.2, reach) * (rank === 0 ? 1 : 0.74);
  return (progress - peak) / span;
}
function tuftRelease(group, count, progress, shift, reach) {
  const t = 1 - Math.abs(tuftPhase(group, count, progress, shift, reach));
  if (t <= 0) return 0;
  return (group === 0 || group === count - 1 ? 1 : 0.76) * t * t * (3 - 2 * t);
}
var liftHalfGap = 0.13;
function tuftContact(group, count, progress, shift, reach, branch) {
  if (group !== 0 && group !== count - 1) return 1;
  const phase = tuftPhase(group, count, progress, shift, reach);
  const lift = branch === 1 ? -0.14 : branch === 0 ? 0.34 : 0.1;
  const t = clamp4((Math.abs(phase - lift) - liftHalfGap) / (phase < lift ? 0.34 : 0.43));
  return t * t * (3 - 2 * t);
}
function joinedCenter(wrapped, edge, halfWidth2, release) {
  const slack = Math.max(0, Math.abs(wrapped) - edge);
  const pull = Math.min(slack * 0.92, edge);
  const travel = Math.min(0.19 * halfWidth2, Math.abs(wrapped));
  return wrapped + Math.sign(wrapped) * (release * (travel + pull) - pull);
}
function blendBands(points, body, alpha) {
  const spreads = points.map((p, i) => {
    const wet = body[i];
    const offset = (p.x - wet.x) * p.nx + (p.y - wet.y) * p.ny;
    const left = wet.left - offset, right = wet.right + offset;
    return { left: edgeSpread(p.left, left, right), right: edgeSpread(p.right, right, left) };
  });
  if (!spreads.some((s) => s.left || s.right)) return split(points, alpha);
  const layers = [-1, -0.5, 0, 0.5, 1];
  const opacity = 1 - (1 - alpha) ** (1 / layers.length);
  return layers.flatMap((k) => split(k === 0 ? points : points.map((p, i) => ({
    ...p,
    left: p.left + k * spreads[i].left,
    right: p.right + k * spreads[i].right
  })), opacity));
}
function prepare2(mark2, study) {
  const cacheable = !study && Object.isFrozen(mark2) && Object.isFrozen(mark2.points) && mark2.points.every(Object.isFrozen) && !!mark2.brush && Object.isFrozen(mark2.brush) && Object.isFrozen(mark2.brush.controls) && mark2.brush.controls.every(Object.isFrozen);
  const stored = cacheable ? cache.get(mark2) : void 0;
  if (stored) return stored;
  const contactSamples = sampleBrushContact(mark2), bands = [];
  const integrated = typeof study === "object" && "integrated" in study && contactSamples.every((s) => s.side === 0) ? study : void 0;
  const spread2 = study === "pressure-release" ? releaseHalfWidths : study === "cushion" || integrated?.refined ? cushionPeak : study === "rebound" || integrated && integrated.omit !== "rebound" ? reboundHalfWidths : void 0;
  const widths = spread2 && contactSamples.every((s) => s.side === 0) ? spread2(contactSamples, mark2.width) : void 0;
  const contact = integrated && widths ? contactSamples.map((s, i) => ({ ...s, halfWidth: widths[i] })) : contactSamples;
  const depleting = integrated ? integrated.omit !== "depletion" : (study === "depletion" || study === "cohesion" || study === "seat") && contact.every((s) => s.side === 0);
  const supplied = depleting ? depleteBrushInk(contact, mark2.width, integrated?.reserve) : contact;
  const samples = integrated?.feed ? feedBrushCore(contact, supplied) : supplied;
  const cohesion = integrated ? integrated.omit !== "cohesion" && samples.map((s) => s.dryness > 0.16) : depleting && (study === "cohesion" || study === "seat") && contact.map((s, i) => s.dryness > 0.16 && s.inkLoad > samples[i].inkLoad);
  const length = samples.at(-1).distance;
  const eligible = study && !spread2 && length > 0 && samples.every((sample) => sample.side === 0 && sample.dryness > 0.16);
  const lift = eligible && (study === "lift-together" || study === "lift-staggered");
  const join = lift || eligible && (study === "joined" || study === "split-return");
  const regroup = join || eligible && (study === "wrapped" || study === "spread");
  const splitReach = join && study !== "joined" ? 1.3 * mark2.width / length : 0;
  const canLift = lift && Math.min(0.2, splitReach) * length * (2 * liftHalfGap) >= 4 && samples.every((sample) => sample.dryness < 0.76 && sample.inkLoad > 0);
  const frames = eligible && (study === "fixed" || study === "turn" || study === "return") ? samples.map((sample) => twistFrame(study, sample.distance / length)) : void 0;
  const dip = eligible && typeof study === "object" && "dip" in study ? study.dip : eligible && (study === "even" || study === "positive" || study === "negative") ? study : void 0;
  const mixSupply = integrated && integrated.omit !== "mixing" && contact.every((s) => s.dryness > 0.16 && s.dryness < 0.76);
  const mixing = mixSupply ? "blend" : eligible && typeof study === "object" && "mixing" in study && samples.every((s) => s.dryness < 0.76) ? study.mixing : void 0;
  const wetBody = samples.map((sample, index) => {
    const halfWidth2 = widths?.[index] ?? sample.halfWidth;
    const fineScale = Math.max(1.4, mark2.width * 0.075);
    const broadScale = Math.max(5, mark2.width * 0.38);
    const leftGrain = noise3(mark2.seed, sample.distance / fineScale, 600);
    const rightGrain = noise3(mark2.seed, sample.distance / fineScale + 7.3, 601);
    const leftBody = noise3(mark2.seed, sample.distance / broadScale, 620);
    const rightBody = noise3(mark2.seed, sample.distance / broadScale + 3.7, 621);
    const side2 = sample.side * Math.sin(sample.angle);
    const roughness = (0.035 + sample.pressure * 0.075 + sample.dryness * 0.1) * Math.min(1, mark2.width / 5);
    const leftRough = roughness * (1 + Math.max(0, -side2) * 2.1);
    const rightRough = roughness * (1 + Math.max(0, side2) * 2.1);
    const contact2 = clamp4(1 - Math.pow(sample.dryness / 0.76, 1.18)) * sample.inkLoad;
    const left = clamp4(contact2 * (1 - leftRough * (0.25 + leftGrain * 0.75) - (1 - leftBody) * 0.1));
    const right = clamp4(contact2 * (1 - rightRough * (0.25 + rightGrain * 0.75) - (1 - rightBody) * 0.1));
    return {
      x: sample.centerX,
      y: sample.centerY,
      nx: sample.nx,
      ny: sample.ny,
      left: halfWidth2 * left,
      right: halfWidth2 * right,
      distance: sample.distance
    };
  });
  const count = 7 + Math.floor(hash4(mark2.seed, 0, 700) * 3);
  const weights = Array.from({ length: count }, (_, group) => 0.35 + hash4(mark2.seed, group, 701) * 1.3);
  const sum = weights.reduce((a, b) => a + b, 0);
  let before = 0;
  const centers = weights.map((weight) => {
    const center = -1 + (before + weight * 0.5) / sum * 2;
    before += weight;
    return center;
  });
  const initial = dip && centers.map((u, i) => dipLoad(dip, u, weights[i] / sum));
  const loads = mixing && initial ? exchangeInk(weights, initial) : initial;
  const mixed = mixSupply && depleting ? samples.map((s, i) => exchangeInk(
    weights,
    centers.map((u) => tuftInkLoad(contactSamples[i].inkLoad, s.inkLoad, clamp4(u, -0.96, 0.96)))
  )) : void 0;
  for (let fiber = 0; fiber < count * 3; fiber++) {
    const group = Math.floor(fiber / 3), branch = fiber % 3;
    const centerOfTuft = centers[group];
    const offset = clamp4(centerOfTuft + (branch === 0 ? 0 : (hash4(mark2.seed, fiber, 702) - 0.5) * 0.19), -0.96, 0.96);
    const breadth = branch === 0 ? weights[group] / sum * (0.76 + hash4(mark2.seed, group, 703) * 0.74) : (0.055 + hash4(mark2.seed, fiber, 704) * 0.24) / count;
    const phase = hash4(mark2.seed, group, 705) * 17;
    const shift = regroup ? (hash4(mark2.seed, group, 706) - 0.5) * 0.07 : 0;
    const tuft = frames ? twistTuft(offset, group, hash4(mark2.seed, 0, 707)) : void 0;
    const points = samples.map((sample, index) => {
      const along = sample.distance / Math.max(3, mark2.width * (0.14 + hash4(mark2.seed, group, 706) * 0.45));
      const shared = noise3(mark2.seed, along * 0.65 + phase, 710 + group);
      const local = noise3(mark2.seed, along * 1.7 + phase, 800 + fiber);
      const slow = noise3(mark2.seed, along * 0.27 + phase, 900 + group);
      const baseContact = local * 0.33 + shared * 0.5 + slow * 0.17;
      const contact2 = (study === "broken" || integrated?.refined) && sample.dryness > 0.48 ? brokenContact(
        baseContact,
        sample.dryness,
        noise3(mark2.seed, along * 0.38 + phase, 1200 + group),
        noise3(mark2.seed, along * 1.26, 1250 + fiber)
      ) : baseContact;
      const rupture = noise3(mark2.seed, sample.distance / Math.max(3, mark2.width * 0.3), 720);
      const roughSide = Math.max(0, -offset * sample.side * Math.sin(sample.angle));
      const inkLoad = branch === 0 && mixed ? mixed[index][group] : depleting ? tuftInkLoad(contactSamples[index].inkLoad, sample.inkLoad, offset) : sample.inkLoad;
      const threshold = 0.025 + Math.pow(sample.dryness, 1.25) * 0.52 + (1 - inkLoad) * 0.48 + sample.dryness * clamp4(0.48 - rupture) * 0.5 + roughSide * 0.14;
      const amount = clamp4((contact2 - threshold) / 0.19);
      const taper = amount * amount * (3 - 2 * amount);
      const wander = ((slow - 0.5) * 0.24 + (shared - 0.5) * 0.12) * Math.min(1, mark2.width / 5);
      const halfWidth2 = widths?.[index] ?? sample.halfWidth;
      const u = clamp4(offset + wander, -0.99, 0.99);
      const originalCenter = u * halfWidth2;
      let center = originalCenter;
      if (regroup) {
        const t = sample.distance / length;
        center = tuftOffset(u, t, shift, study === "spread") * halfWidth2;
        if (join) {
          const edge2 = center < 0 ? wetBody[index].right : wetBody[index].left;
          const release = tuftRelease(group, count, t, shift, splitReach);
          center = joinedCenter(center, edge2, halfWidth2, release * clamp4(1.4 - shared));
        }
      }
      if (frames && tuft) center = projectTuft(u, tuft.depth, frames[index]) * halfWidth2;
      const endReach = Math.min(length * 0.08, mark2.width * 0.2);
      const entryDistance = hash4(mark2.seed, group, 730) * endReach;
      const finishDistance = hash4(mark2.seed, group, 731) * endReach;
      const ends = endReach > 0 ? clamp4((sample.distance + endReach - entryDistance) / endReach) * clamp4((length - sample.distance + endReach - finishDistance) / endReach) : 1;
      const touching = canLift ? tuftContact(
        group,
        count,
        sample.distance / length,
        shift,
        splitReach,
        study === "lift-staggered" ? branch : void 0
      ) : 1;
      const radius = Math.max(0, Math.min(
        halfWidth2 - Math.abs(originalCenter),
        halfWidth2 * breadth * (0.48 + slow * 1.2) * taper * ends
      )) * inkLoad * touching;
      const edge = noise3(mark2.seed, sample.distance / Math.max(1.2, mark2.width * 0.055), 950 + fiber);
      const wet = clamp4((0.48 - sample.dryness) / 0.32);
      const upper = halfWidth2 * (1 - wet) + wetBody[index].left * wet;
      const lower = -halfWidth2 * (1 - wet) - wetBody[index].right * wet;
      const clippedCenter = clamp4(center, lower, upper);
      const left = Math.max(0, Math.min(upper, center + radius * (0.72 + edge * 0.28)) - clippedCenter);
      const right = Math.max(0, clippedCenter - Math.max(lower, center - radius * (1 - edge * 0.28)));
      return {
        x: sample.centerX + sample.nx * clippedCenter,
        y: sample.centerY + sample.ny * clippedCenter,
        nx: sample.nx,
        ny: sample.ny,
        left,
        right,
        distance: sample.distance
      };
    });
    const alpha = mark2.opacity * (branch === 0 ? 0.65 + hash4(mark2.seed, group, 740) * 0.3 : 0.4 + hash4(mark2.seed, fiber, 741) * 0.46);
    const load = loads?.[group] ?? tuft?.load ?? 1;
    const gathered = cohesion ? cohereTuft(points, wetBody, cohesion, mark2.width) : points;
    const deposits = cohesion && (study === "seat" || integrated?.refined) ? seatTufts(gathered, wetBody, mark2.width) : gathered;
    bands.push(...mixing === "blend" && branch === 0 ? blendBands(deposits, wetBody, alpha * load) : split(deposits, alpha * load));
  }
  bands.push(...split(wetBody, mark2.opacity * 0.94 * (dip ? dipLoad(dip, 0, 1) : 1)));
  bands.push(...releaseFilaments(mark2, samples));
  const plan = { length, bands };
  if (cacheable) cache.set(mark2, plan);
  return plan;
}
function prefix(points, distance3) {
  if (!points.length || points[0].distance >= distance3) return [];
  if (points.at(-1).distance <= distance3) return points;
  const end = points.findIndex((point2) => point2.distance >= distance3);
  const a = points[end - 1], b = points[end], t = (distance3 - a.distance) / (b.distance - a.distance);
  const nx = a.nx * (1 - t) + b.nx * t, ny = a.ny * (1 - t) + b.ny * t, magnitude = Math.hypot(nx, ny);
  return [...points.slice(0, end), {
    x: a.x * (1 - t) + b.x * t,
    y: a.y * (1 - t) + b.y * t,
    nx: magnitude > 1e-8 ? nx / magnitude : b.nx,
    ny: magnitude > 1e-8 ? ny / magnitude : b.ny,
    left: a.left * (1 - t) + b.left * t,
    right: a.right * (1 - t) + b.right * t,
    distance: distance3
  }];
}
function ribbon(ctx, points) {
  if (points.length < 2) return;
  ctx.beginPath();
  points.forEach((point2, index) => {
    const x = point2.x + point2.nx * point2.left, y = point2.y + point2.ny * point2.left;
    if (index === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  const last = points.at(-1);
  const lastCap = (last.left + last.right) * 0.28;
  ctx.quadraticCurveTo(
    last.x + last.ny * lastCap,
    last.y - last.nx * lastCap,
    last.x - last.nx * last.right,
    last.y - last.ny * last.right
  );
  for (let i = points.length - 2; i >= 0; i--) {
    const point2 = points[i];
    ctx.lineTo(point2.x - point2.nx * point2.right, point2.y - point2.ny * point2.right);
  }
  const first = points[0];
  const firstCap = (first.left + first.right) * 0.28;
  ctx.quadraticCurveTo(
    first.x - first.ny * firstCap,
    first.y + first.nx * firstCap,
    first.x + first.nx * first.left,
    first.y + first.ny * first.left
  );
  ctx.closePath();
  ctx.fill();
}
function drawContactStroke(ctx, mark2, progress, study) {
  const plan = prepare2(mark2, study);
  ctx.save();
  try {
    if (mark2.clip) {
      ctx.beginPath();
      mark2.clip.forEach((point2, index) => index ? ctx.lineTo(point2.x, point2.y) : ctx.moveTo(point2.x, point2.y));
      ctx.closePath();
      ctx.clip();
    }
    ctx.fillStyle = "#171b18";
    ctx.fillStyle = mark2.ink;
    for (const band of plan.bands) {
      ctx.globalAlpha = band.alpha;
      ribbon(ctx, prefix(band.points, plan.length * progress));
    }
  } finally {
    ctx.restore();
  }
}

// src/canvas.ts
var TAU2 = Math.PI * 2;
var EPSILON3 = 1e-8;
var refinedContact = { integrated: true, omit: void 0, reserve: "core", feed: true, refined: true };
var strokeSamples = /* @__PURE__ */ new WeakMap();
function clamp5(value, low = 0, high = 1) {
  return Math.max(low, Math.min(high, value));
}
function mix3(a, b, t) {
  return a + (b - a) * t;
}
function hash5(seed2, index, channel = 0) {
  let value = ((seed2 | 0) ^ Math.imul(index | 0, 2654435761) ^ Math.imul(channel | 0, 2246822519)) >>> 0;
  value = Math.imul(value ^ value >>> 16, 2146121005);
  value = Math.imul(value ^ value >>> 15, 2221713035);
  return ((value ^ value >>> 16) >>> 0) / 4294967296;
}
function noise4(seed2, position, channel = 0) {
  const left = Math.floor(position);
  const t = position - left;
  return mix3(hash5(seed2, left, channel), hash5(seed2, left + 1, channel), t * t * (3 - 2 * t));
}
function finite5(value, name) {
  if (!Number.isFinite(value)) throw new RangeError(`${name} must be finite`);
}
function range(value, name, low, high) {
  finite5(value, name);
  if (value < low || value > high) throw new RangeError(`${name} must be in ${low}..${high}`);
}
function validatePoints(points, name, minimum) {
  if (!Array.isArray(points) || points.length < minimum) {
    throw new RangeError(`${name} must contain at least ${minimum} points`);
  }
  for (const point2 of points) {
    finite5(point2.x, `${name}.x`);
    finite5(point2.y, `${name}.y`);
    if (point2.pressure !== void 0) range(point2.pressure, `${name}.pressure`, 0, 1);
  }
}
function validate(scene, options) {
  if (options.profile !== void 0 && options.profile !== "classic" && options.profile !== "refined") {
    throw new RangeError("Unknown render profile");
  }
  if (scene.version !== 1) throw new RangeError("Unsupported ink scene version");
  finite5(scene.width, "scene.width");
  finite5(scene.height, "scene.height");
  if (scene.width <= 0 || scene.height <= 0) throw new RangeError("Scene dimensions must be positive");
  if (options.time !== void 0) finite5(options.time, "time");
  if (options.paperTexture !== void 0) range(options.paperTexture, "paperTexture", 0, 1);
  if (!Array.isArray(scene.marks)) throw new TypeError("scene.marks must be an array");
  for (const mark2 of scene.marks) {
    range(mark2.opacity, "mark.opacity", 0, 1);
    finite5(mark2.start, "mark.start");
    finite5(mark2.duration, "mark.duration");
    if (mark2.start < 0 || mark2.duration < 0) throw new RangeError("Mark timing must be nonnegative");
    if (mark2.kind === "stroke") {
      validatePoints(mark2.points, "stroke.points", 2);
      finite5(mark2.width, "stroke.width");
      if (mark2.width <= 0) throw new RangeError("stroke.width must be positive");
      range(mark2.dryness, "stroke.dryness", 0, 1);
      finite5(mark2.tipAngle, "stroke.tipAngle");
      if (mark2.nib !== "round" && mark2.nib !== "flat") throw new RangeError("Unknown stroke nib");
      if (mark2.smoothing !== void 0 && mark2.smoothing !== "linear" && mark2.smoothing !== "catmull-rom") {
        throw new RangeError("Unknown stroke smoothing");
      }
      if (mark2.clip !== void 0) validatePoints(mark2.clip, "stroke.clip", 3);
      if (mark2.brush !== void 0) copyStrokeBrush(mark2.brush);
    } else if (mark2.kind === "wash") {
      validatePoints(mark2.outline, "wash.outline", 3);
      range(mark2.roughness, "wash.roughness", 0, 1);
      if (!Number.isInteger(mark2.passes) || mark2.passes < 1 || mark2.passes > 32) {
        throw new RangeError("wash.passes must be an integer in 1..32");
      }
    } else {
      throw new RangeError("Unknown ink mark kind");
    }
  }
}
function polygon(ctx, points) {
  const first = points[0];
  if (!first) return;
  ctx.beginPath();
  ctx.moveTo(first.x, first.y);
  for (let i = 1; i < points.length; i++) {
    const point2 = points[i];
    ctx.lineTo(point2.x, point2.y);
  }
  ctx.closePath();
}
function progressAt(start, duration, time) {
  if (time < start) return 0;
  return duration === 0 ? 1 : clamp5((time - start) / duration);
}
function sampleStroke(mark2) {
  const stored = strokeSamples.get(mark2);
  if (stored) return stored;
  const samples = sampleStrokePath(mark2.points, {
    spacing: clamp5(mark2.width * 0.12, 0.65, 4),
    smoothing: mark2.smoothing ?? "linear"
  });
  if (Object.isFrozen(mark2) && Object.isFrozen(mark2.points) && mark2.points.every(Object.isFrozen)) {
    strokeSamples.set(mark2, samples);
  }
  return samples;
}
function partialSamples(samples, progress) {
  if (progress >= 1 || samples.length < 2) return samples;
  const distance3 = samples[samples.length - 1].distance * progress;
  const end = samples.findIndex((sample) => sample.distance >= distance3);
  if (end <= 0) return [samples[0]];
  const active = samples.slice(0, end);
  const a = samples[end - 1];
  const b = samples[end];
  const t = (distance3 - a.distance) / (b.distance - a.distance);
  const nx = mix3(a.nx, b.nx, t);
  const ny = mix3(a.ny, b.ny, t);
  const normalLength = Math.hypot(nx, ny);
  active.push({
    x: mix3(a.x, b.x, t),
    y: mix3(a.y, b.y, t),
    pressure: mix3(a.pressure, b.pressure, t),
    distance: distance3,
    nx: normalLength > EPSILON3 ? nx / normalLength : b.nx,
    ny: normalLength > EPSILON3 ? ny / normalLength : b.ny
  });
  return active;
}
function halfWidth(mark2, sample) {
  let support = 1;
  if (mark2.nib === "flat") {
    const across = sample.nx * Math.cos(mark2.tipAngle) + sample.ny * Math.sin(mark2.tipAngle);
    const along = -sample.nx * Math.sin(mark2.tipAngle) + sample.ny * Math.cos(mark2.tipAngle);
    support = Math.hypot(across, along * 0.16);
  }
  const variation = 1 + (noise4(mark2.seed, sample.distance / Math.max(5, mark2.width), 1) - 0.5) * (0.1 + mark2.dryness * 0.32);
  return mark2.width * sample.pressure * support * variation * 0.5;
}
function roundMossRibbon(ctx, samples, scale) {
  const side2 = (sample, sign) => {
    const width = ("radius" in sample ? sample.radius : sample.halfWidth) * scale * sign;
    return { x: sample.x + sample.nx * width, y: sample.y + sample.ny * width };
  };
  const ring = samples.map((s) => side2(s, 1)).concat(samples.map((s) => side2(s, -1)).reverse());
  const last = ring[ring.length - 1];
  ctx.beginPath();
  ctx.moveTo((last.x + ring[0].x) / 2, (last.y + ring[0].y) / 2);
  for (let i = 0; i < ring.length; i++) {
    const p = ring[i], next = ring[(i + 1) % ring.length];
    ctx.quadraticCurveTo(p.x, p.y, (p.x + next.x) / 2, (p.y + next.y) / 2);
  }
  ctx.closePath();
}
function ribbon2(ctx, samples, scale = 1, round = false) {
  if (round) return roundMossRibbon(ctx, samples, scale);
  ctx.beginPath();
  for (let i = 0; i < samples.length; i++) {
    const sample = samples[i];
    const width = sample.halfWidth * scale;
    const x = sample.x + sample.nx * width;
    const y = sample.y + sample.ny * width;
    if (i === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  }
  for (let i = samples.length - 1; i >= 0; i--) {
    const sample = samples[i];
    const width = sample.halfWidth * scale;
    ctx.lineTo(sample.x - sample.nx * width, sample.y - sample.ny * width);
  }
  ctx.closePath();
}
function fiberRun(ctx, samples, round = false) {
  if (samples.length < 2) return;
  if (round) {
    roundMossRibbon(ctx, samples, 1);
    ctx.fill();
    return;
  }
  ctx.beginPath();
  for (let i = 0; i < samples.length; i++) {
    const sample = samples[i];
    const x = sample.x + sample.nx * sample.radius;
    const y = sample.y + sample.ny * sample.radius;
    if (i === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  }
  for (let i = samples.length - 1; i >= 0; i--) {
    const sample = samples[i];
    ctx.lineTo(sample.x - sample.nx * sample.radius, sample.y - sample.ny * sample.radius);
  }
  ctx.closePath();
  ctx.fill();
}
function drawDot(ctx, mark2, sample, progress) {
  const radius = mark2.width * sample.pressure * 0.5;
  if (radius <= 0) return;
  ctx.save();
  try {
    ctx.beginPath();
    ctx.ellipse(sample.x, sample.y, radius, radius * (mark2.nib === "flat" ? 0.16 : 1), mark2.tipAngle, 0, TAU2);
    ctx.clip();
    ctx.globalAlpha = mark2.opacity * (1 - mark2.dryness) * progress;
    ctx.fill();
    const flecks = Math.min(180, Math.max(8, Math.ceil(radius * radius * 0.5)));
    ctx.globalAlpha = mark2.opacity * (0.25 + mark2.dryness * 0.5) * progress;
    for (let i = 0; i < flecks; i++) {
      const x = sample.x + (hash5(mark2.seed, i, 71) * 2 - 1) * radius;
      const y = sample.y + (hash5(mark2.seed, i, 72) * 2 - 1) * radius;
      const size = Math.max(0.3, radius * 0.12);
      ctx.fillRect(x, y, size, size * 0.45);
    }
  } finally {
    ctx.restore();
  }
}
function retimeContacts(mark2, path5, visible, group, fiber, contactLength, phase) {
  const scale = Math.max(8, mark2.width * 1.3);
  const lag = (hash5(mark2.seed, fiber, 264) - 0.5) * 0.38;
  const at3 = (distance4, stretch, delay) => noise4(mark2.seed, distance4 / (contactLength * stretch) + phase, fiber + 43) * 0.74 + noise4(mark2.seed, distance4 / scale + delay, group + 231) * 0.26;
  const timing2 = path5.map((p) => at3(p.distance, 1, 0));
  const guide = path5.map((p) => at3(p.distance, 2.6, lag));
  const span = mark2.width * 2.6;
  let end = span * (0.4 + hash5(mark2.seed, fiber, 265) * 0.6);
  for (let first = 1; first < path5.length - 1; ) {
    if (path5[first].pressure < 0.3) {
      first++;
      continue;
    }
    let last = first + 1;
    while (last < path5.length - 1 && path5[last].distance < end && path5[last].pressure >= 0.3) last++;
    const indices = Array.from({ length: last - first }, (_, j) => first + j);
    indices.sort((a, b) => guide[a] - guide[b]);
    const values = timing2.slice(first, last).sort((a, b) => a - b);
    for (let j = 0; j < indices.length; j++) timing2[indices[j]] = values[j];
    first = last;
    end = path5[first].distance + span;
  }
  const tip = visible.length - 1;
  const distance3 = visible[tip].distance;
  if (tip > 0 && distance3 < path5[tip].distance) {
    const a = path5[tip - 1].distance, b = path5[tip].distance;
    const from = timing2[tip - 1], to = timing2[tip];
    timing2[tip] = from === at3(a, 1, 0) && to === at3(b, 1, 0) ? at3(distance3, 1, 0) : mix3(from, to, (distance3 - a) / (b - a));
  }
  return timing2;
}
function drawStroke(ctx, mark2, progress, mode2, moss) {
  const complete = sampleStroke(mark2);
  if (mode2 === "refined" && mark2.nib === "flat" && mark2.points.length >= 3 && mark2.points.length <= 5 && complete.at(-1).distance <= mark2.width * 6 && !mark2.points.some((p, i) => i > 0 && i < mark2.points.length - 1 && p.pressure === 0)) {
    moss = mark2.points.length === 5 ? "both" : "edge";
  }
  const round = moss === "edge" || moss === "both";
  const split2 = moss === "tufts" || moss === "both";
  const samples = partialSamples(complete, progress).map((sample) => ({
    ...sample,
    halfWidth: halfWidth(mark2, sample),
    // Neighboring tufts reuse four broad contact fields rather than recomputing each one.
    contact: Array.from({ length: 4 }, (_, group) => noise4(mark2.seed, sample.distance / Math.max(8, mark2.width * 1.3), group + 231))
  }));
  ctx.save();
  try {
    if (mark2.clip) {
      polygon(ctx, mark2.clip);
      ctx.clip();
    }
    ctx.fillStyle = "#171b18";
    ctx.fillStyle = mark2.ink;
    if (samples.length === 1) {
      drawDot(ctx, mark2, samples[0], progress);
      return;
    }
    const base = mark2.opacity * Math.pow(Math.max(0, 1 - mark2.dryness / 0.78), 1.7);
    if (base > 0) {
      if (mark2.dryness < 0.3 && mark2.width > 3) {
        ctx.globalAlpha = base * 0.09;
        ctx.shadowColor = "#171b18";
        ctx.shadowColor = mark2.ink;
        ctx.shadowBlur = Math.min(3, mark2.width * 0.12) * (1 - mark2.dryness);
        ribbon2(ctx, samples, 1.035, round);
        ctx.fill();
        ctx.shadowBlur = 0;
      }
      ctx.globalAlpha = base * 0.9;
      ribbon2(ctx, samples, 1, round);
      ctx.fill();
    }
    const count = Math.round(clamp5(mark2.width * 0.45 + 6, 8, 24));
    const length = complete[complete.length - 1].distance || 1;
    for (let fiber = 0; fiber < count; fiber++) {
      const broad = fiber % 6 === 0;
      const offset = (hash5(mark2.seed, fiber, 81) * 2 - 1) * (broad ? 0.68 : 0.92);
      const breadth = (broad ? 2.4 + hash5(mark2.seed, fiber, 51) * 1.4 : 0.18 + Math.pow(hash5(mark2.seed, fiber, 51), 2) * 1.3) / count;
      const contactLength = Math.max(3, mark2.width * (0.2 + hash5(mark2.seed, fiber, 82) * 0.55));
      const phase = hash5(mark2.seed, fiber, 83) * 19;
      const liftAt = split2 ? 0.18 + 0.64 * hash5(mark2.seed, fiber, 311) : 0;
      const shift = split2 ? (hash5(mark2.seed, fiber, 312) - 0.5) * 0.46 : 0;
      const group = Math.floor((offset + 1) * 2);
      const timing2 = mode2 && mark2.width >= 6 && mark2.dryness >= 0.6 ? retimeContacts(mark2, complete, samples, group, fiber, contactLength, phase) : void 0;
      const run = [];
      let previous;
      ctx.globalAlpha = mark2.opacity * (0.22 + hash5(mark2.seed, fiber, 14) * 0.58) * (0.5 + mark2.dryness * 0.5);
      if (split2 && broad) ctx.globalAlpha *= 0.75;
      for (let i = 0; i < samples.length; i++) {
        const sample = samples[i];
        const along = sample.distance / contactLength + phase;
        const shared = sample.contact[group];
        const contact = timing2?.[i] ?? noise4(mark2.seed, along, fiber + 43) * 0.74 + shared * 0.26;
        const threshold = 0.04 + mark2.dryness * 0.48 + Math.pow(mark2.dryness, 3) * 0.17 - (broad ? 0.06 * (1 - mark2.dryness) : 0) + (1 - sample.pressure) * 0.09 + mark2.dryness * sample.distance / length * 0.06;
        const amount = clamp5((contact - threshold) / 0.22);
        const taper = amount * amount * (3 - 2 * amount);
        const drift = noise4(mark2.seed, along * 0.47, fiber + 17);
        let wander = (drift - 0.5) * 0.19 + (shared - 0.5) * 0.12;
        let band = sample.halfWidth * breadth * (0.35 + drift * 1.2) * taper;
        if (split2) {
          const delta = sample.distance / length - liftAt;
          const reach = 0.19 + mark2.dryness * 0.16;
          const u = clamp5((Math.abs(delta) / reach - 0.24) / 0.76);
          const returnWeight = u * u * (3 - 2 * u);
          band *= broad ? 0.85 + 0.6 * returnWeight + 0.38 * sample.pressure : 1.28 * returnWeight;
          wander += clamp5(delta / reach, -1, 1) * shift;
        }
        let center = clamp5(offset + wander, -0.98, 0.98) * sample.halfWidth;
        if (split2 && broad) center *= 1 - 0.32 * sample.pressure;
        const radius = Math.max(0, Math.min(band, sample.halfWidth - Math.abs(center)));
        const point2 = {
          x: sample.x + sample.nx * center,
          y: sample.y + sample.ny * center,
          nx: sample.nx,
          ny: sample.ny,
          radius
        };
        if (radius > EPSILON3) {
          if (run.length === 0 && previous) run.push(previous);
          run.push(point2);
        } else if (run.length > 0) {
          run.push(point2);
          fiberRun(ctx, run, round);
          run.length = 0;
        }
        previous = point2;
      }
      fiberRun(ctx, run, round);
    }
  } finally {
    ctx.restore();
  }
}
function roughOutline(mark2, pass) {
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  for (const point2 of mark2.outline) {
    minX = Math.min(minX, point2.x);
    minY = Math.min(minY, point2.y);
    maxX = Math.max(maxX, point2.x);
    maxY = Math.max(maxY, point2.y);
  }
  const diagonal = Math.hypot(maxX - minX, maxY - minY);
  const amplitude = Math.min(16, diagonal * 0.035) * mark2.roughness;
  const result = [];
  let distance3 = 0;
  const perimeter = mark2.outline.reduce((sum, point2, index) => {
    const next = mark2.outline[(index + 1) % mark2.outline.length];
    return sum + Math.hypot(next.x - point2.x, next.y - point2.y);
  }, 0);
  const spacing = Math.max(3, perimeter / 4096);
  for (let i = 0; i < mark2.outline.length; i++) {
    const a = mark2.outline[i];
    const b = mark2.outline[(i + 1) % mark2.outline.length];
    const length = Math.hypot(b.x - a.x, b.y - a.y);
    const steps = Math.max(1, Math.ceil(length / spacing));
    const nx = length < EPSILON3 ? 0 : -(b.y - a.y) / length;
    const ny = length < EPSILON3 ? 0 : (b.x - a.x) / length;
    for (let j = 0; j < steps; j++) {
      const t = j / steps;
      const variation = (noise4(mark2.seed, (distance3 + length * t) / 12, pass + 101) * 2 - 1) * amplitude;
      const displacement = variation * Math.sin(Math.PI * t);
      result.push({ x: mix3(a.x, b.x, t) + nx * displacement, y: mix3(a.y, b.y, t) + ny * displacement });
    }
    distance3 += length;
  }
  return result;
}
function drawWash(ctx, mark2, progress) {
  ctx.save();
  try {
    ctx.fillStyle = "#171b18";
    ctx.fillStyle = mark2.ink;
    const passOpacity = 1 - Math.pow(1 - mark2.opacity * progress, 1 / mark2.passes);
    for (let pass = 0; pass < mark2.passes; pass++) {
      ctx.globalAlpha = passOpacity;
      ctx.shadowColor = "#171b18";
      ctx.shadowColor = mark2.ink;
      ctx.shadowBlur = mark2.roughness * 2;
      polygon(ctx, roughOutline(mark2, pass));
      ctx.fill();
    }
  } finally {
    ctx.restore();
  }
}
function drawPaper(ctx, scene, strength) {
  if (strength === 0) return;
  const count = Math.min(12e3, Math.ceil(scene.width * scene.height / 180));
  ctx.fillStyle = "#504638";
  ctx.globalAlpha = strength * 0.17;
  for (let i = 0; i < count; i++) {
    const x = hash5(scene.seed, i, 201) * scene.width;
    const y = hash5(scene.seed, i, 202) * scene.height;
    ctx.fillRect(x, y, 0.35 + hash5(scene.seed, i, 203) * 1.1, 0.2 + hash5(scene.seed, i, 204) * 0.45);
  }
}
function renderCanvas(ctx, scene, options = {}) {
  return paintScene(ctx, scene, options);
}
function paintScene(ctx, scene, options, study, moss) {
  validate(scene, options);
  const refined = options.profile === "refined" && !study && !moss;
  const ordinary2 = refined ? "refined" : study === "feibai" ? "feibai" : void 0;
  const controlled = study === "feibai" ? void 0 : study;
  const time = options.time ?? Infinity;
  let strokeCount = 0;
  let washCount = 0;
  ctx.save();
  try {
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.globalAlpha = 1;
    ctx.globalCompositeOperation = "source-over";
    ctx.shadowBlur = 0;
    ctx.shadowOffsetX = 0;
    ctx.shadowOffsetY = 0;
    ctx.filter = "none";
    if (options.clear !== false) ctx.clearRect(0, 0, ctx.canvas.width, ctx.canvas.height);
    ctx.setTransform(ctx.canvas.width / scene.width, 0, 0, ctx.canvas.height / scene.height, 0, 0);
    if (options.clear !== false) {
      ctx.fillStyle = "#f2efe6";
      ctx.fillStyle = scene.background;
      ctx.fillRect(0, 0, scene.width, scene.height);
      drawPaper(ctx, scene, options.paperTexture ?? 0.06);
    }
    for (const mark2 of scene.marks) {
      const progress = progressAt(mark2.start, mark2.duration, time);
      if (progress <= 0 || mark2.opacity <= 0) continue;
      ctx.globalAlpha = 1;
      if (mark2.kind === "stroke") {
        if (mark2.brush) {
          const useProfile = refined && mark2.width >= 6 && !mark2.brush.controls.some((c) => c.side);
          drawContactStroke(ctx, mark2, progress, useProfile ? refinedContact : controlled);
        } else drawStroke(
          ctx,
          mark2,
          progress,
          ordinary2,
          moss && mark2.nib === "flat" && mark2.points.length === 5 ? moss : void 0
        );
        strokeCount++;
      } else {
        drawWash(ctx, mark2, progress);
        washCount++;
      }
    }
  } finally {
    ctx.restore();
  }
  return { visibleMarks: strokeCount + washCount, strokeCount, washCount };
}

// src/ink-process.ts
var GENERATOR2 = "ink-layer-process-v1";
var MAX_LAYERS = 32;
var MAX_STROKES = 512;
var MAX_SOURCE_POINTS2 = 4096;
var MAX_CELLS = 262144;
var layerFields = /* @__PURE__ */ new Set(["id", "strokes", "concentration", "water", "at", "dryAfter", "mode", "edgeSoftness", "edgeDeposit", "edgeWidth"]);
var strokeFields2 = /* @__PURE__ */ new Set(["points", "options"]);
var strokeOptionFields = /* @__PURE__ */ new Set([
  "id",
  "width",
  "opacity",
  "dryness",
  "smoothing",
  "seed",
  "clip",
  "axis",
  "entry",
  "finish",
  "pressureProfile",
  "turn",
  "rhythm",
  "drag",
  "strength",
  "controls",
  "gestureModel"
]);
var processOptionFields = /* @__PURE__ */ new Set(["width", "height", "seed", "background", "ink", "wetModel"]);
var pointFields = /* @__PURE__ */ new Set(["x", "y", "pressure"]);
var vectorFields = /* @__PURE__ */ new Set(["x", "y"]);
var controlFields = /* @__PURE__ */ new Set(["at", "pressure", "side", "angle", "dryness", "inkLoad"]);
var resultLayerFields = /* @__PURE__ */ new Set(["id", "marks", "concentration", "water", "at", "dryAfter", "mode", "edgeSoftness", "edgeDeposit", "edgeWidth"]);
var markFields = /* @__PURE__ */ new Set([
  "kind",
  "id",
  "points",
  "width",
  "ink",
  "opacity",
  "dryness",
  "nib",
  "smoothing",
  "tipAngle",
  "seed",
  "clip",
  "start",
  "duration",
  "brush"
]);
var clamp6 = (value) => Math.max(0, Math.min(1, value));
function fields2(value, allowed, name) {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new TypeError(`${name} must be an object`);
  for (const key of Object.keys(value)) if (!allowed.has(key)) throw new RangeError(`Unsupported ${name} field: ${key}`);
}
function finite6(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new TypeError(`${name} must be finite`);
  return value;
}
function positive3(value, name) {
  if (finite6(value, name) <= 0) throw new RangeError(`${name} must be positive`);
  return value;
}
function nonnegative(value, name) {
  if (finite6(value, name) < 0) throw new RangeError(`${name} must be nonnegative`);
  return value;
}
function unit2(value, name) {
  finite6(value, name);
  if (value < 0 || value > 1) throw new RangeError(`${name} must be in 0..1`);
  return value;
}
function identifier(value, name) {
  if (typeof value !== "string" || !value.trim()) throw new TypeError(`${name} must be a nonempty string`);
  return value;
}
function seedValue4(value) {
  finite6(value, "seed");
  if (!Number.isSafeInteger(value)) throw new RangeError("seed must be a safe integer");
  return value >>> 0;
}
function colour2(value, name) {
  if (typeof value !== "string" || !/^#[0-9a-f]{6}$/i.test(value)) throw new RangeError(`${name} must be a #RRGGBB colour`);
  return value.toLowerCase();
}
function mode(value) {
  if (value !== "glaze" && value !== "wet-mix") throw new RangeError("Unknown ink layer mode");
  return value;
}
function hashText2(value) {
  let result = 2166136261;
  for (let i = 0; i < value.length; i++) result = Math.imul(result ^ value.charCodeAt(i), 16777619);
  return result >>> 0;
}
function hash6(seed2, a, b) {
  let value = ((seed2 | 0) ^ Math.imul(a | 0, 2654435761) ^ Math.imul(b | 0, 2246822519)) >>> 0;
  value = Math.imul(value ^ value >>> 16, 2146121005);
  value = Math.imul(value ^ value >>> 15, 2221713035);
  return ((value ^ value >>> 16) >>> 0) / 4294967296;
}
function noise5(seed2, along, across) {
  const x = Math.floor(along), y = Math.floor(across), a = along - x, b = across - y;
  const u = a * a * (3 - 2 * a), v = b * b * (3 - 2 * b);
  return (hash6(seed2, x, y) * (1 - u) + hash6(seed2, x + 1, y) * u) * (1 - v) + (hash6(seed2, x, y + 1) * (1 - u) + hash6(seed2, x + 1, y + 1) * u) * v;
}
function canonicalOptions(options) {
  fields2(options, processOptionFields, "ink process option");
  if (options.wetModel !== void 0 && options.wetModel !== "settling-v1") throw new RangeError("Unsupported ink wet model");
  return Object.freeze({
    width: positive3(options.width, "width"),
    height: positive3(options.height, "height"),
    seed: seedValue4(options.seed ?? 1),
    background: colour2(options.background ?? "#f5f2e9", "background"),
    ink: colour2(options.ink ?? "#20251f", "ink"),
    ...options.wetModel === void 0 ? {} : { wetModel: options.wetModel }
  });
}
function validateStrokeSource(source2) {
  fields2(source2, strokeFields2, "ink stroke source");
  if (!Array.isArray(source2.points) || source2.points.length > MAX_SOURCE_POINTS2) throw new RangeError("Ink stroke sources support at most 4096 points");
  for (const point2 of source2.points) fields2(point2, pointFields, "ink stroke point");
  if (source2.options !== void 0) {
    fields2(source2.options, strokeOptionFields, "ink stroke option");
    if (source2.options.controls !== void 0) {
      if (!Array.isArray(source2.options.controls)) throw new TypeError("controls must be an array");
      for (const control of source2.options.controls) fields2(control, controlFields, "ink stroke control");
    }
    if (source2.options.clip !== void 0) {
      if (!Array.isArray(source2.options.clip)) throw new TypeError("clip must be an array");
      for (const point2 of source2.options.clip) fields2(point2, vectorFields, "ink stroke clip point");
    }
  }
}
function layerState(source2) {
  return {
    id: identifier(source2.id, "layer.id"),
    concentration: unit2(source2.concentration ?? 0.5, "layer.concentration"),
    water: unit2(source2.water ?? 0.5, "layer.water"),
    at: nonnegative(source2.at ?? 0, "layer.at"),
    dryAfter: nonnegative(source2.dryAfter ?? 2, "layer.dryAfter"),
    mode: mode(source2.mode ?? "glaze"),
    ...source2.edgeSoftness === void 0 ? {} : { edgeSoftness: unit2(source2.edgeSoftness, "layer.edgeSoftness") },
    ...source2.edgeDeposit === void 0 ? {} : { edgeDeposit: unit2(source2.edgeDeposit, "layer.edgeDeposit") },
    ...source2.edgeWidth === void 0 ? {} : { edgeWidth: unit2(source2.edgeWidth, "layer.edgeWidth") }
  };
}
function copySourceOptions(source2, canonical) {
  if (source2.options === void 0) return void 0;
  const owned = {};
  for (const key of Object.keys(source2.options)) {
    const value = source2.options[key];
    if (value !== void 0) owned[key] = key === "id" ? value : canonical[key];
  }
  return Object.freeze(owned);
}
function createInkProcessDocument(layers, options) {
  const canonical = canonicalOptions(options);
  if (!Array.isArray(layers) || layers.length > MAX_LAYERS) throw new RangeError("Ink processes support at most 32 layers");
  const ids = /* @__PURE__ */ new Set(), markIds = /* @__PURE__ */ new Set();
  let count = 0, previousTime = -1;
  const authored = [], compiled = [];
  for (const source2 of layers) {
    fields2(source2, layerFields, "ink layer source");
    const state = layerState(source2);
    if (ids.has(state.id)) throw new RangeError(`Duplicate ink layer id: ${state.id}`);
    ids.add(state.id);
    if (state.at < previousTime) throw new RangeError("Ink layer times must be nondecreasing");
    previousTime = state.at;
    if (!Array.isArray(source2.strokes) || (count += source2.strokes.length) > MAX_STROKES) throw new RangeError("Ink processes support at most 512 strokes");
    const strokes = [], marks = [];
    for (const [index, stroke] of source2.strokes.entries()) {
      validateStrokeSource(stroke);
      const localId = stroke.options?.id ?? `stroke-${index + 1}`, id2 = `${state.id}/${identifier(localId, "stroke.id")}`;
      if (markIds.has(id2)) throw new RangeError(`Duplicate ink stroke id: ${id2}`);
      markIds.add(id2);
      const document = createBrushDocument(stroke.points, {
        ...stroke.options,
        id: id2,
        seed: stroke.options?.seed ?? (canonical.seed ^ hashText2(id2)) >>> 0,
        ink: canonical.ink,
        start: 0,
        duration: 0
      });
      const ownedOptions = copySourceOptions(stroke, document.recipe.options);
      strokes.push(Object.freeze({ points: document.recipe.points, ...ownedOptions === void 0 ? {} : { options: ownedOptions } }));
      marks.push(document.result);
    }
    const sparse = { id: state.id, strokes: Object.freeze(strokes) };
    for (const key of ["concentration", "water", "at", "dryAfter", "mode", "edgeSoftness", "edgeDeposit", "edgeWidth"]) if (source2[key] !== void 0) sparse[key] = state[key];
    authored.push(Object.freeze(sparse));
    compiled.push(Object.freeze({ ...state, marks: Object.freeze(marks) }));
  }
  const result = Object.freeze({ version: 1, ...canonical, layers: Object.freeze(compiled) });
  const recipe = Object.freeze({ version: 1, generator: GENERATOR2, layers: Object.freeze(authored), options: canonical });
  return Object.freeze({ version: 1, recipe, result });
}
function assertRecipe3(recipe) {
  if (!recipe || recipe.version !== 1) throw new RangeError("Unsupported ink process recipe version");
  fields2(recipe, /* @__PURE__ */ new Set(["version", "generator", "layers", "options"]), "ink process recipe");
  if (recipe.generator !== GENERATOR2) throw new RangeError("Unsupported ink process generator");
}
function compileInkProcessRecipe(recipe) {
  assertRecipe3(recipe);
  return createInkProcessDocument(recipe.layers, recipe.options).result;
}
function reviseInkProcessDocument(document, patch) {
  if (!document || document.version !== 1) throw new RangeError("Unsupported ink process document version");
  fields2(document, /* @__PURE__ */ new Set(["version", "recipe", "result"]), "ink process document");
  assertRecipe3(document.recipe);
  fields2(patch, /* @__PURE__ */ new Set(["layers", "options"]), "ink process patch");
  if (patch.options !== void 0) fields2(patch.options, processOptionFields, "ink process option");
  return createInkProcessDocument(
    patch.layers === void 0 ? document.recipe.layers : patch.layers,
    { ...document.recipe.options, ...patch.options }
  );
}
var maskCache = /* @__PURE__ */ new WeakMap();
var validated = /* @__PURE__ */ new WeakSet();
function deeplyFrozen(value, seen = /* @__PURE__ */ new WeakSet()) {
  if (!value || typeof value !== "object") return true;
  if (seen.has(value)) return true;
  seen.add(value);
  if (!Object.isFrozen(value)) return false;
  return Object.values(value).every((child) => deeplyFrozen(child, seen));
}
function validateProcess(process) {
  const immutable = deeplyFrozen(process);
  if (immutable && validated.has(process)) return true;
  if (!process || process.version !== 1) throw new RangeError("Unsupported ink process version");
  fields2(process, /* @__PURE__ */ new Set(["version", "width", "height", "seed", "background", "ink", "wetModel", "layers"]), "ink process");
  canonicalOptions({
    width: process.width,
    height: process.height,
    seed: process.seed,
    background: process.background,
    ink: process.ink,
    ...process.wetModel === void 0 ? {} : { wetModel: process.wetModel }
  });
  seedValue4(process.seed);
  colour2(process.background, "background");
  colour2(process.ink, "ink");
  if (!Array.isArray(process.layers) || process.layers.length > MAX_LAYERS) throw new RangeError("Ink processes support at most 32 layers");
  const ids = /* @__PURE__ */ new Set(), markIds = /* @__PURE__ */ new Set();
  const scene = createInkScene({ width: 1, height: 1 });
  let previous = -1, count = 0;
  for (const layer of process.layers) {
    fields2(layer, resultLayerFields, "compiled ink layer");
    const state = {
      id: identifier(layer.id, "layer.id"),
      concentration: unit2(layer.concentration, "layer.concentration"),
      water: unit2(layer.water, "layer.water"),
      at: nonnegative(layer.at, "layer.at"),
      dryAfter: nonnegative(layer.dryAfter, "layer.dryAfter"),
      mode: mode(layer.mode)
    };
    if (layer.edgeSoftness !== void 0) unit2(layer.edgeSoftness, "layer.edgeSoftness");
    if (layer.edgeDeposit !== void 0) unit2(layer.edgeDeposit, "layer.edgeDeposit");
    if (layer.edgeWidth !== void 0) unit2(layer.edgeWidth, "layer.edgeWidth");
    if (ids.has(state.id)) throw new RangeError(`Duplicate ink layer id: ${state.id}`);
    ids.add(state.id);
    if (state.at < previous) throw new RangeError("Ink layer times must be nondecreasing");
    previous = state.at;
    if (!Array.isArray(layer.marks) || (count += layer.marks.length) > MAX_STROKES) throw new RangeError("Ink processes support at most 512 strokes");
    for (const mark2 of layer.marks) {
      fields2(mark2, markFields, "compiled ink stroke");
      if (mark2.kind !== "stroke" || mark2.start !== 0 || mark2.duration !== 0 || mark2.ink !== process.ink) throw new RangeError("Compiled ink strokes must use process pigment and layer timing");
      identifier(mark2.id, "stroke.id");
      positive3(mark2.width, "stroke.width");
      unit2(mark2.opacity, "stroke.opacity");
      unit2(mark2.dryness, "stroke.dryness");
      seedValue4(mark2.seed);
      finite6(mark2.tipAngle, "stroke.tipAngle");
      if (mark2.nib !== "round" && mark2.nib !== "flat") throw new RangeError("Unknown compiled ink nib");
      if (markIds.has(mark2.id)) throw new RangeError(`Duplicate ink stroke id: ${mark2.id}`);
      markIds.add(mark2.id);
      if (mark2.brush !== void 0) {
        fields2(mark2.brush, /* @__PURE__ */ new Set(["version", "controls"]), "compiled ink brush");
        if (Array.isArray(mark2.brush.controls)) for (const control of mark2.brush.controls) fields2(control, controlFields, "compiled ink control");
      }
      scene.stroke(mark2.points, mark2);
    }
  }
  if (immutable) validated.add(process);
  return immutable;
}
function inside(x, y, polygon5) {
  let contained2 = false;
  for (let i = 0, j = polygon5.length - 1; i < polygon5.length; j = i++) {
    const a = polygon5[i], b = polygon5[j];
    if (a.y > y !== b.y > y && x < (b.x - a.x) * (y - a.y) / (b.y - a.y) + a.x) contained2 = !contained2;
  }
  return contained2;
}
function rasterStroke(mark2, columns, rows, cellSize, paperSeed, edgeSoftness = 0, interior) {
  const result = new Float32Array(columns * rows);
  const nearest2 = new Float64Array(result.length);
  nearest2.fill(Infinity);
  const marginAt = new Float64Array(result.length);
  marginAt.fill(-Infinity);
  const alongAt = new Float64Array(result.length), acrossAt = new Float64Array(result.length);
  const drynessAt = new Float32Array(result.length), loadAt = new Float32Array(result.length);
  const widthAt2 = new Float64Array(result.length), sideAt = new Float32Array(result.length);
  const samples = sampleBrushContact(mark2);
  const segment = (a, b) => {
    const dx = b.centerX - a.centerX, dy = b.centerY - a.centerY, lengthSquared = dx * dx + dy * dy;
    const reach = Math.max(a.halfWidth, b.halfWidth) + cellSize;
    if (!Number.isFinite(lengthSquared) || !Number.isFinite(reach)) throw new RangeError("Ink contact exceeds finite raster coordinates");
    if (a.halfWidth === 0 && b.halfWidth === 0) return;
    const x0 = Math.max(0, Math.floor((Math.min(a.centerX, b.centerX) - reach) / cellSize));
    const x1 = Math.min(columns - 1, Math.floor((Math.max(a.centerX, b.centerX) + reach) / cellSize));
    const y0 = Math.max(0, Math.floor((Math.min(a.centerY, b.centerY) - reach) / cellSize));
    const y1 = Math.min(rows - 1, Math.floor((Math.max(a.centerY, b.centerY) + reach) / cellSize));
    for (let y = y0; y <= y1; y++) for (let x = x0; x <= x1; x++) {
      const px = (x + 0.5) * cellSize, py = (y + 0.5) * cellSize;
      if (mark2.clip && !inside(px, py, mark2.clip)) continue;
      const t = lengthSquared > 1e-16 ? clamp6(((px - a.centerX) * dx + (py - a.centerY) * dy) / lengthSquared) : 0;
      const halfWidth2 = a.halfWidth + (b.halfWidth - a.halfWidth) * t;
      if (halfWidth2 <= 0) continue;
      const cx = a.centerX + dx * t, cy = a.centerY + dy * t, distance3 = Math.hypot(px - cx, py - cy);
      const edge = clamp6((halfWidth2 - distance3) / cellSize + 0.5);
      if (edge === 0) continue;
      const index = y * columns + x;
      if (edge > result[index]) result[index] = edge;
      marginAt[index] = Math.max(marginAt[index], halfWidth2 - distance3);
      if (distance3 < nearest2[index]) {
        nearest2[index] = distance3;
        alongAt[index] = a.distance + (b.distance - a.distance) * t;
        const nx = a.nx + (b.nx - a.nx) * t, ny = a.ny + (b.ny - a.ny) * t;
        acrossAt[index] = ((px - cx) * nx + (py - cy) * ny) / Math.max(1, mark2.width);
        drynessAt[index] = a.dryness + (b.dryness - a.dryness) * t;
        loadAt[index] = a.inkLoad + (b.inkLoad - a.inkLoad) * t;
        widthAt2[index] = halfWidth2;
        sideAt[index] = a.side + (b.side - a.side) * t;
      }
    }
  };
  for (let i = 1; i < samples.length; i++) segment(samples[i - 1], samples[i]);
  for (let i = 0; i < result.length; i++) {
    if (result[i] === 0) continue;
    const along = alongAt[i], across = acrossAt[i], dryness = drynessAt[i], load = loadAt[i];
    const warp = noise5(mark2.seed ^ 2123724318, along / Math.max(5, mark2.width * 0.36), across * 4 + 13) - 0.5;
    const fibers = noise5(mark2.seed, along / Math.max(3, mark2.width * 0.39), across * 27 + warp * 2.8 + 19);
    const shared = noise5(mark2.seed ^ 1374496523, along / Math.max(6, mark2.width), across * 5 + warp + 7);
    const threshold = 0.08 + dryness * 0.6 + (1 - load) * 0.38;
    const broken = clamp6((fibers * 0.73 + shared * 0.27 - threshold) / 0.21);
    const solid = clamp6(1 - dryness / 0.64);
    const px = (i % columns + 0.5) * cellSize, py = (Math.floor(i / columns) + 0.5) * cellSize;
    const paper = noise5(paperSeed ^ 928523121, px * 0.29 + py * 0.09, py * 0.34);
    const roughSide = clamp6(0.5 + across * sideAt[i] * 2.5);
    const erosion = Math.min(widthAt2[i] * 0.23, 0.35 + mark2.width * 0.028) * (0.1 + paper * 0.42 + shared * 0.48) * (0.7 + roughSide * Math.abs(sideAt[i]) * 1.8);
    const edge = Math.min(result[i], clamp6((marginAt[i] - erosion) / cellSize + 0.5));
    const body = 0.72 + 0.28 * noise5(paperSeed ^ 328562723, px * 0.17, py * 0.23);
    result[i] = edge * load * mark2.opacity * body * (solid + (1 - solid) * broken);
    if (interior && result[i] > 0) interior[i] = Math.max(interior[i], clamp6((marginAt[i] - erosion) / Math.max(cellSize, widthAt2[i])));
    if (edgeSoftness > 0) {
      const reach = Math.max(cellSize, widthAt2[i]) * edgeSoftness * (0.84 + paper * 0.32);
      const fade = clamp6((marginAt[i] - erosion) / reach);
      result[i] = result[i] * fade * fade * (3 - 2 * fade);
    }
  }
  return result;
}
function prepareMasks(process, columns, rows, cellSize, immutable) {
  const cached = immutable ? maskCache.get(process)?.get(cellSize) : void 0;
  if (cached) return cached;
  const layers = process.layers.map((layer) => {
    const coverage = new Float32Array(columns * rows);
    const deposit = layer.edgeDeposit ?? 0, bandWidth = layer.edgeWidth ?? 0.22;
    const interior = deposit > 0 && bandWidth > 0 ? new Float32Array(coverage.length) : void 0;
    for (const mark2 of layer.marks) {
      const contact = rasterStroke(mark2, columns, rows, cellSize, process.seed, layer.edgeSoftness ?? 0, interior);
      for (let i = 0; i < contact.length; i++) coverage[i] = coverage[i] + contact[i];
    }
    if (interior) {
      const seed2 = process.seed ^ hashText2(layer.id);
      const weights = new Float32Array(coverage.length);
      let mass = 0, weightedMass = 0;
      for (let i = 0; i < coverage.length; i++) {
        const contact = coverage[i];
        if (contact <= 0) continue;
        const x = (i % columns + 0.5) * cellSize, y = (Math.floor(i / columns) + 0.5) * cellSize;
        const field = getFractalNoise2D(x / 19 + 7.173, y / 23 + 11.317, seed2, 3);
        const depth = clamp6(interior[i] / (0.88 + field * 0.27));
        const gate = clamp6(0.48 + field * 1.1);
        weights[i] = 1 + deposit * 4 * accumulateEdge(depth, bandWidth) * gate;
        mass += contact;
        weightedMass += contact * weights[i];
      }
      const normalization = weightedMass > 0 ? mass / weightedMass : 1;
      for (let i = 0; i < coverage.length; i++) if (coverage[i] > 0) coverage[i] = coverage[i] * weights[i] * normalization;
    }
    return coverage;
  });
  const needsWetMaps = process.layers.some((layer, index) => layer.mode === "wet-mix" && layer.water > 0 && process.layers.slice(0, index).some((earlier) => earlier.water > 0 && earlier.dryAfter > layer.at - earlier.at));
  const paper = needsWetMaps || process.wetModel ? paperField(process.seed, columns, rows, cellSize, process.wetModel) : { uptake: new Float32Array(0), horizontal: new Float32Array(0), vertical: new Float32Array(0) };
  const wetLayers = needsWetMaps ? layers.map((layer) => spread(layer, columns, rows, cellSize, paper)) : [];
  const masks = { columns, rows, layers, wetLayers, paper };
  if (immutable) {
    let scales = maskCache.get(process);
    if (!scales) {
      scales = /* @__PURE__ */ new Map();
      maskCache.set(process, scales);
    }
    if (scales.size >= 2) scales.delete(scales.keys().next().value);
    scales.set(cellSize, masks);
  }
  return masks;
}
function paperField(seed2, columns, rows, cellSize, model) {
  const uptake = new Float32Array(columns * rows), horizontal = new Float32Array(uptake.length), vertical = new Float32Array(uptake.length);
  for (let y = 0; y < rows; y++) for (let x = 0; x < columns; x++) {
    const px = (x + 0.5) * cellSize, py = (y + 0.5) * cellSize, i = y * columns + x;
    const coarse = noise5(seed2 ^ 1831565813, px / 11, py / 11);
    const grain = noise5(seed2 ^ 73244475, px / 3.2 + py / 17, py / 4.7);
    uptake[i] = clamp6((coarse * 0.65 + grain * 0.35 - 0.18) / 0.65);
    if (model) {
      const field = getFractalNoise2D(px / 31 + 7.17, py / 27 + 11.31, seed2 ^ 1922716147, 4);
      uptake[i] = clamp6(0.45 + field * 0.64 + (grain - 0.5) * 0.25);
    }
    const angle = (noise5(seed2 ^ 295559667, px / 43, py / 43) - 0.5) * Math.PI;
    horizontal[i] = 0.22 + 0.78 * Math.cos(angle) ** 2;
    vertical[i] = 0.22 + 0.78 * Math.sin(angle) ** 2;
  }
  return { uptake, horizontal, vertical };
}
function spread(mask, columns, rows, cellSize, paper) {
  const radius = Math.max(1, Math.min(8, Math.ceil(7 / cellSize)));
  const result = new Float32Array(mask.length);
  const stencil = [];
  for (let dy = -radius; dy <= radius; dy++) for (let dx = -radius; dx <= radius; dx++) {
    const distance3 = Math.hypot(dx, dy);
    if (distance3 < radius + 0.25) stencil.push({ dx, dy, weight: clamp6((radius + 0.25 - distance3) / Math.max(1, radius * 0.65)) });
  }
  for (let y = 0; y < rows; y++) for (let x = 0; x < columns; x++) {
    const i = y * columns + x;
    let maximum = clamp6(mask[i]);
    for (const { dx, dy, weight } of stencil) {
      const sx = x + dx, sy = y + dy;
      if (sx >= 0 && sx < columns && sy >= 0 && sy < rows) maximum = Math.max(maximum, mask[sy * columns + sx] * weight);
    }
    result[i] = Math.max(clamp6(mask[i]), clamp6(maximum) * (0.22 + paper.uptake[i] * 0.78));
  }
  return result;
}
function exchange(density, mobility, columns, rows, steps, paper) {
  const change = new Float64Array(density.length);
  const capacity = new Float32Array(density.length);
  for (let y = 0; y < rows; y++) for (let x = 0; x < columns; x++) {
    const i = y * columns + x, wet = mobility[i];
    let neighbour = wet;
    if (x > 0) neighbour = Math.max(neighbour, mobility[i - 1]);
    if (x + 1 < columns) neighbour = Math.max(neighbour, mobility[i + 1]);
    if (y > 0) neighbour = Math.max(neighbour, mobility[i - columns]);
    if (y + 1 < rows) neighbour = Math.max(neighbour, mobility[i + columns]);
    const front = neighbour > 0 ? clamp6((neighbour - wet) / neighbour) : 0;
    capacity[i] = 0.75 + paper.uptake[i] * 0.75 + front * (0.35 + paper.uptake[i] * 0.55);
  }
  for (let step = 0; step < steps; step++) {
    change.fill(0);
    const pair = (a, b, alignment) => {
      const conductance = Math.min(mobility[a], mobility[b]) * 0.13 * (alignment[a] + alignment[b]) * 0.5;
      if (conductance <= 0) return;
      const flux = (density[a] / capacity[a] - density[b] / capacity[b]) * conductance;
      change[a] = change[a] - flux;
      change[b] = change[b] + flux;
    };
    for (let y = 0; y < rows; y++) for (let x = 0; x < columns; x++) {
      const index = y * columns + x;
      if (x + 1 < columns) pair(index, index + 1, paper.horizontal);
      if (y + 1 < rows) pair(index, index + columns, paper.vertical);
    }
    for (let i = 0; i < density.length; i++) density[i] = density[i] + change[i];
  }
}
function depositAtFront(density, mobility, front, columns, rows, cellSize, paper, seed2, marks) {
  const reach = Math.max(1, Math.min(4, Math.round(3 / cellSize)));
  const horizontal = new Float32Array(density.length), vertical = new Float32Array(density.length);
  const release = new Float32Array(density.length);
  const directions = marks.flatMap((mark2) => mark2.points.slice(1).flatMap((b, index) => {
    const a = mark2.points[index], dx = b.x - a.x, dy = b.y - a.y, lengthSquared = dx * dx + dy * dy;
    if (lengthSquared <= cellSize * cellSize) return [];
    const length = Math.sqrt(lengthSquared);
    return [{ x: a.x, y: a.y, dx, dy, lengthSquared, ux: dx / length, uy: dy / length, reachSquared: (mark2.width * 0.9 + 8) ** 2 }];
  }));
  const at3 = (x, y) => front[Math.max(0, Math.min(rows - 1, y)) * columns + Math.max(0, Math.min(columns - 1, x))];
  for (let y = 0; y < rows; y++) for (let x = 0; x < columns; x++) {
    const i = y * columns + x, center = front[i];
    if (mobility[i] <= 0 || center <= 0) continue;
    const left = at3(x - reach, y), right = at3(x + reach, y), up = at3(x, y - reach), down = at3(x, y + reach);
    const high = Math.max(center, left, right, up, down), low = Math.min(center, left, right, up, down);
    const margin = clamp6(((high - low) / Math.max(0.01, high) - 0.22) / 0.48);
    if (margin === 0) continue;
    const px = (x + 0.5) * cellSize, py = (y + 0.5) * cellSize;
    const gate = clamp6((noise5(seed2 ^ 2052007857, px / 17 + py / 61, py / 13) * 0.72 + noise5(seed2 ^ 1407593427, px / 6, py / 8) * 0.28 - 0.47) / 0.25);
    if (gate === 0) continue;
    const dx = (left - right) * paper.horizontal[i], dy = (up - down) * paper.vertical[i];
    const magnitude = Math.abs(dx) + Math.abs(dy);
    if (magnitude <= 1e-8) continue;
    horizontal[i] = dx / magnitude;
    vertical[i] = dy / magnitude;
    let directionX = 0, directionY = 0, nearest2 = Infinity;
    for (const direction of directions) {
      const t = clamp6(((px - direction.x) * direction.dx + (py - direction.y) * direction.dy) / direction.lengthSquared);
      const distanceSquared = (px - direction.x - direction.dx * t) ** 2 + (py - direction.y - direction.dy * t) ** 2;
      if (distanceSquared < nearest2 && distanceSquared < direction.reachSquared) {
        nearest2 = distanceSquared;
        directionX = direction.ux;
        directionY = direction.uy;
      }
    }
    const facing = 0.28 + 0.72 * clamp6(0.5 + (dx * directionX + dy * directionY) / magnitude);
    const lodged = clamp6((0.58 - center / Math.max(0.01, high)) / 0.3) * gate;
    release[i] = 0.22 * margin * gate * facing * (1 - lodged) * Math.sqrt(clamp6(mobility[i]));
  }
  const change = new Float64Array(density.length);
  const steps = Math.max(3, Math.min(10, Math.round(9 / cellSize)));
  for (let step = 0; step < steps; step++) {
    change.fill(0);
    for (let y = 0; y < rows; y++) for (let x = 0; x < columns; x++) {
      const i = y * columns + x, amount = density[i] * release[i];
      if (amount <= 0) continue;
      const dx = horizontal[i], dy = vertical[i];
      const move = (target, weight) => {
        if (target < 0 || target >= density.length || mobility[target] <= 0 || front[target] <= 0) return;
        const pigment = amount * weight;
        change[i] = change[i] - pigment;
        change[target] = change[target] + pigment;
      };
      if (dx > 0 && x + 1 < columns) move(i + 1, dx);
      else if (dx < 0 && x > 0) move(i - 1, -dx);
      if (dy > 0 && y + 1 < rows) move(i + columns, dy);
      else if (dy < 0 && y > 0) move(i - columns, -dy);
    }
    for (let i = 0; i < density.length; i++) density[i] = density[i] + change[i];
  }
}
function carryToWetFront(pigment, mobility, front, columns, rows, cellSize, paper, seed2, wicking) {
  const targets = new Int32Array(pigment.length);
  targets.fill(-1);
  const release = new Float32Array(pigment.length);
  const gradientReach = Math.max(1, Math.min(8, Math.round(5 / cellSize)));
  const reach = Math.max(2, Math.min(24, Math.round(14 / cellSize)));
  const trail = wicking ? new Int32Array(reach) : void 0;
  const change = new Float64Array(pigment.length);
  const at3 = (x, y) => front[Math.max(0, Math.min(rows - 1, y)) * columns + Math.max(0, Math.min(columns - 1, x))];
  for (let y = 0; y < rows; y++) for (let x = 0; x < columns; x++) {
    const i = y * columns + x, wet = front[i];
    if (wet <= 0 || mobility[i] <= 0) continue;
    const px = (x + 0.5) * cellSize, py = (y + 0.5) * cellSize;
    const field = noise5(seed2 ^ 2170462527, px / 21 + 4.7, py / 25 + 7.3) - 0.5;
    let dx = at3(x - gradientReach, y) - at3(x + gradientReach, y);
    let dy = at3(x, y - gradientReach) - at3(x, y + gradientReach);
    dx += field * 0.18;
    dy += (noise5(seed2 ^ 1132114217, px / 27 + 13.1, py / 19 + 19.7) - 0.5) * 0.18;
    dx *= paper.horizontal[i];
    dy *= paper.vertical[i];
    const magnitude = Math.hypot(dx, dy);
    if (magnitude < 1e-8) continue;
    dx /= magnitude;
    dy /= magnitude;
    let target = -1, count = 0, capacity = 0;
    for (let step = 1; step <= reach; step++) {
      const tx = Math.round(x + dx * step), ty = Math.round(y + dy * step);
      if (tx < 0 || tx >= columns || ty < 0 || ty >= rows) break;
      const next = ty * columns + tx;
      if (mobility[next] <= 0 || front[next] <= 0) break;
      if (trail && next !== target) {
        trail[count++] = next;
        capacity += 0.25 + paper.uptake[next];
      }
      target = next;
      if (front[next] < wet * (0.3 + paper.uptake[next] * 0.25)) break;
    }
    if (target !== -1 && target !== i) {
      targets[i] = target;
      const segment = clamp6((0.26 + field * 1.4 + (paper.uptake[target] - 0.5) * 0.4) / 0.45);
      release[i] = 0.68 * Math.sqrt(clamp6(front[i])) * (0.65 + paper.uptake[target] * 0.35) * segment;
      if (trail && capacity > 0) {
        const amount = pigment[i] * release[i];
        change[i] = change[i] - amount;
        change[target] = change[target] + amount * 0.3;
        for (let j = 0; j < count; j++) {
          const recipient = trail[j];
          change[recipient] = change[recipient] + amount * 0.7 * (0.25 + paper.uptake[recipient]) / capacity;
        }
      }
    }
  }
  if (trail) {
    for (let i = 0; i < pigment.length; i++) pigment[i] = pigment[i] + change[i];
    return;
  }
  for (let step = 0; step < 2; step++) {
    change.fill(0);
    for (let i = 0; i < pigment.length; i++) {
      const target = targets[i];
      if (target < 0) continue;
      const amount = pigment[i] * release[i];
      change[i] = change[i] - amount;
      change[target] = change[target] + amount;
    }
    for (let i = 0; i < pigment.length; i++) pigment[i] = pigment[i] + change[i];
  }
}
function wickIntoPaper(moving, bound, wet, water, masks, cellSize) {
  const { columns, rows, paper } = masks;
  const initial = moving.slice(), mobility = new Float32Array(moving.length);
  const reach = Math.max(1, Math.min(8, Math.ceil(6 / cellSize)));
  for (let i = 0; i < wet.length; i++) {
    if (wet[i] === 0) continue;
    const x = i % columns, y = Math.floor(i / columns);
    let exposure = moving[i] === 0 ? 1 : 0;
    for (let d = 1; exposure === 0 && d <= reach; d++) {
      if (x >= d && moving[i - d] === 0 || x + d < columns && moving[i + d] === 0 || y >= d && moving[i - d * columns] === 0 || y + d < rows && moving[i + d * columns] === 0) {
        exposure = (reach + 1 - d) / reach;
      }
    }
    mobility[i] = exposure * water * Math.sqrt(wet[i]) * (0.25 + 0.75 * paper.uptake[i]);
  }
  const steps = Math.max(1, Math.min(64, Math.round(48 / (cellSize * cellSize))));
  exchange(moving, mobility, columns, rows, steps, paper);
  for (let i = 0; i < moving.length; i++) {
    const received = Math.max(0, moving[i] - initial[i]);
    const trapped = received * (0.2 + 0.6 * paper.uptake[i]);
    moving[i] = moving[i] - trapped;
    bound[i] = bound[i] + trapped;
  }
}
function bridgeFibres(moving, water, masks, cellSize) {
  const { columns, rows, paper } = masks;
  const mobility = moving.map((value) => value > 0 ? water : 0);
  exchange(moving, mobility, columns, rows, Math.max(1, Math.min(18, Math.round(6 / cellSize ** 2))), paper);
}
function wetDisplayDensity(total, a, b) {
  if (total <= 1 || a <= 0 || b <= 0) return total;
  const shared = 1 / Math.hypot(1 / a, 1 / b, 1 / (total - 1));
  return total - 0.9 * shared * shared / (shared + 0.2);
}
function rasterizeSettling(process, masks, activeLayers, cellSize, wicking) {
  const { columns, rows, paper } = masks, size = columns * rows;
  const wetLayers = wicking && !masks.wetLayers.length ? masks.layers.slice(0, activeLayers).map((layer) => spread(layer, columns, rows, cellSize, paper)) : masks.wetLayers;
  const mobile = [], settled = [];
  let wetOverlap;
  let interactions = 0, previousAt = 0;
  const frontAt = (front, x, y) => front[Math.max(0, Math.min(rows - 1, y)) * columns + Math.max(0, Math.min(columns - 1, x))];
  for (let index = 0; index < activeLayers; index++) {
    const layer = process.layers[index];
    for (let contributor = 0; contributor < index; contributor++) {
      const source2 = process.layers[contributor];
      const age = source2.dryAfter > 0 ? clamp6((layer.at - source2.at) / source2.dryAfter) : 1;
      const oldAge = source2.dryAfter > 0 ? clamp6((previousAt - source2.at) / source2.dryAfter) : 1;
      for (let i = 0; i < size; i++) {
        const exponent = 1.1 + paper.uptake[i] * 1.6;
        const ratio = oldAge < 1 ? Math.pow((1 - age) / (1 - oldAge), exponent) : 0;
        const amount = mobile[contributor][i] * (1 - ratio);
        mobile[contributor][i] = mobile[contributor][i] - amount;
        settled[contributor][i] = settled[contributor][i] + amount;
      }
    }
    previousAt = layer.at;
    const moving = new Float32Array(size), bound = new Float32Array(size);
    for (let i = 0; i < size; i++) {
      const amount = masks.layers[index][i] * layer.concentration * 2.6;
      const release = layer.dryAfter > 0 ? layer.water * (0.76 - paper.uptake[i] * 0.22) : 0;
      moving[i] = amount * release;
      bound[i] = amount - moving[i];
    }
    if (wicking && layer.water > 0 && layer.dryAfter > 0 && layer.concentration > 0) {
      if (wicking === "mixing" || wicking === "refined") bridgeFibres(moving, layer.water, masks, cellSize);
      wickIntoPaper(moving, bound, wetLayers[index], layer.water, masks, cellSize);
    }
    mobile.push(moving);
    settled.push(bound);
    if (layer.mode !== "wet-mix" || layer.water === 0) continue;
    const previousWater = new Float32Array(size), contributors = [index];
    for (let earlier = 0; earlier < index; earlier++) {
      const source2 = process.layers[earlier];
      if (source2.water === 0 || source2.dryAfter === 0 || layer.at - source2.at >= source2.dryAfter) continue;
      const remaining = source2.water * (1 - (layer.at - source2.at) / source2.dryAfter);
      const wet = wetLayers[earlier];
      for (let i = 0; i < size; i++) previousWater[i] = Math.max(previousWater[i], wet[i] * remaining);
      contributors.push(earlier);
    }
    if (contributors.length === 1) continue;
    const incoming = wetLayers[index], mobility = new Float32Array(size), front = new Float32Array(size);
    let affected = false;
    for (let i = 0; i < size; i++) {
      const x = (i % columns + 0.5) * cellSize, y = (Math.floor(i / columns) + 0.5) * cellSize;
      const field = getFractalNoise2D(x / 29 + 17.3, y / 23 + 9.7, process.seed ^ hashText2(layer.id), 4);
      const irregular = clamp6(0.58 + field * 0.65);
      mobility[i] = Math.min(previousWater[i], incoming[i] * layer.water) * irregular;
      if (wicking === "uptake" || wicking === "refined") {
        const saturation = previousWater[i];
        const uptake = paper.uptake[i] * (1 - saturation) * Math.sqrt(mobility[i]);
        const trapped = moving[i] * uptake;
        moving[i] = moving[i] - trapped;
        bound[i] = bound[i] + trapped;
        mobility[i] = clamp6(mobility[i] * (0.48 + 1.65 * saturation));
      }
      front[i] = Math.min(previousWater[i], incoming[i] * layer.water);
      if (mobility[i] > 0) affected = true;
    }
    if (!affected) continue;
    if (wicking === "wet-response" && activeLayers === 2 && layer.dryAfter > 0) wetOverlap = mobility;
    const steps = Math.max(8, Math.min(64, Math.round(64 / cellSize)));
    for (const contributor of contributors) {
      if (process.layers[contributor].concentration === 0) continue;
      const pigment = mobile[contributor];
      carryToWetFront(pigment, mobility, front, columns, rows, cellSize, paper, process.seed ^ hashText2(layer.id), !!wicking);
      exchange(pigment, mobility, columns, rows, steps, paper);
      depositAtFront(
        pigment,
        mobility,
        front,
        columns,
        rows,
        cellSize,
        paper,
        process.seed ^ hashText2(layer.id),
        layer.marks
      );
      for (let y = 0; y < rows; y++) for (let x = 0; x < columns; x++) {
        const i = y * columns + x, center = front[i];
        if (center <= 0 || mobility[i] <= 0) continue;
        const neighbour = Math.max(
          frontAt(front, x - 2, y),
          frontAt(front, x + 2, y),
          frontAt(front, x, y - 2),
          frontAt(front, x, y + 2)
        );
        const edge = clamp6((neighbour - center) / Math.max(0.01, neighbour));
        const amount = pigment[i] * edge * (0.08 + paper.uptake[i] * 0.32);
        pigment[i] = pigment[i] - amount;
        settled[contributor][i] = settled[contributor][i] + amount;
      }
    }
    interactions++;
  }
  const mobileDensity = new Float32Array(size), settledDensity = new Float32Array(size);
  const density = new Float32Array(size), wetness = new Float32Array(size);
  for (let index = 0; index < activeLayers; index++) {
    const source2 = process.layers[index];
    const remaining = source2.dryAfter > 0 ? source2.water * (1 - clamp6((previousAt - source2.at) / source2.dryAfter)) : 0;
    const wet = wetLayers[index] ?? masks.layers[index];
    for (let i = 0; i < size; i++) {
      mobileDensity[i] = mobileDensity[i] + mobile[index][i];
      settledDensity[i] = settledDensity[i] + settled[index][i];
      wetness[i] = Math.max(wetness[i], clamp6(wet[i] * remaining));
    }
  }
  for (let i = 0; i < size; i++) density[i] = mobileDensity[i] + settledDensity[i];
  const frame2 = {
    width: process.width,
    height: process.height,
    columns,
    rows,
    cellSize,
    density,
    activeLayers,
    interactions,
    mobileDensity,
    settledDensity,
    wetness
  };
  if ((wicking === "depth" || wicking === "refined") && interactions > 0) {
    frame2.displayDensity = density.slice();
    const visible = settled;
    for (let k = 0; k < activeLayers; k++) {
      for (let i = 0; i < size; i++) visible[k][i] = visible[k][i] + mobile[k][i];
    }
    const previous = mobile[0];
    for (let k = 1; k < activeLayers; k++) {
      const layer = process.layers[k];
      if (layer.mode !== "wet-mix" || !layer.water || !layer.dryAfter || !layer.concentration) continue;
      previous.fill(0);
      for (let j = 0; j < k; j++) {
        const source2 = process.layers[j];
        if (!source2.water || layer.at - source2.at >= source2.dryAfter || !source2.concentration) continue;
        for (let i = 0; i < size; i++) {
          if (wetLayers[j][i] > 0) previous[i] = previous[i] + visible[j][i];
        }
      }
      for (let i = 0; i < size; i++) {
        if (wetLayers[k][i] <= 0 || previous[i] <= 0) continue;
        const a = previous[i], b = visible[k][i], total = a + b;
        const shared = total - wetDisplayDensity(total, a, b);
        visible[k][i] = b - shared;
        frame2.displayDensity[i] = frame2.displayDensity[i] - shared;
      }
    }
  }
  if (wetOverlap) {
    frame2.displayDensity = density.slice();
    for (let i = 0; i < size; i++) {
      if (wetOverlap[i] <= 0) continue;
      frame2.displayDensity[i] = wetDisplayDensity(
        density[i],
        mobile[0][i] + settled[0][i],
        mobile[1][i] + settled[1][i]
      );
    }
  }
  return frame2;
}
function rasterizeInkProcess(process, options = {}) {
  return rasterize(process, options, options?.profile === "refined" ? "refined" : false);
}
function rasterizePaperStudy(process, options = {}) {
  return rasterize(process, options, true);
}
function rasterizeRefinedWet(process, options, mode2) {
  if (mode2 !== "mixing" && mode2 !== "uptake" && mode2 !== "depth") throw new RangeError("Unknown wet refinement");
  return rasterize(process, options, mode2);
}
function rasterize(process, options, wicking) {
  fields2(options, /* @__PURE__ */ new Set(["time", "cellSize", "profile"]), "ink raster option");
  if (options.profile !== void 0 && options.profile !== "classic" && options.profile !== "refined") {
    throw new RangeError("Invalid render profile");
  }
  if (options.time !== void 0) finite6(options.time, "time");
  const cellSize = positive3(options.cellSize ?? 2, "cellSize"), immutable = validateProcess(process);
  const columns = Math.max(1, Math.ceil(process.width / cellSize)), rows = Math.max(1, Math.ceil(process.height / cellSize));
  if (!Number.isSafeInteger(columns * rows) || columns * rows > MAX_CELLS) throw new RangeError("Ink raster supports at most 262144 cells; increase cellSize");
  const masks = prepareMasks(process, columns, rows, cellSize, immutable);
  const activeLayers = process.layers.filter((layer) => options.time === void 0 || layer.at <= options.time).length;
  if (process.wetModel === "settling-v1") return rasterizeSettling(process, masks, activeLayers, cellSize, wicking);
  const density = new Float32Array(columns * rows);
  const contributions = [];
  let interactions = 0;
  for (let index = 0; index < activeLayers; index++) {
    const layer = process.layers[index], contact = masks.layers[index];
    const pigment = new Float32Array(density.length);
    for (let i = 0; i < pigment.length; i++) pigment[i] = contact[i] * layer.concentration * 2.6;
    contributions.push(pigment);
    if (layer.mode !== "wet-mix" || layer.water === 0) continue;
    const previousWater = new Float32Array(density.length);
    const movable = [index];
    for (let previous = 0; previous < index; previous++) {
      const earlier = process.layers[previous];
      if (earlier.water === 0 || earlier.dryAfter === 0 || layer.at - earlier.at >= earlier.dryAfter) continue;
      const remaining = earlier.water * (1 - (layer.at - earlier.at) / earlier.dryAfter);
      const wet = masks.wetLayers[previous];
      for (let i = 0; i < wet.length; i++) previousWater[i] = Math.max(previousWater[i], wet[i] * remaining);
      movable.push(previous);
    }
    if (movable.length === 1) continue;
    const incoming = masks.wetLayers[index], mobility = new Float32Array(density.length), front = new Float32Array(density.length);
    let affected = false;
    for (let i = 0; i < mobility.length; i++) {
      const x = i % columns, y = Math.floor(i / columns);
      const irregular = 0.24 + 0.76 * noise5(process.seed ^ hashText2(layer.id), x * cellSize / 7, y * cellSize / 7);
      const amount = previousWater[i] * incoming[i] * layer.water * irregular;
      mobility[i] = amount;
      front[i] = Math.min(previousWater[i], incoming[i] * layer.water);
      if (amount > 0) affected = true;
    }
    if (affected) {
      const steps = Math.max(8, Math.min(64, Math.round(64 / cellSize)));
      for (const contributor of movable) {
        if (process.layers[contributor].concentration > 0) {
          exchange(contributions[contributor], mobility, columns, rows, steps, masks.paper);
          depositAtFront(contributions[contributor], mobility, front, columns, rows, cellSize, masks.paper, process.seed ^ hashText2(layer.id), layer.marks);
        }
      }
      interactions++;
    }
  }
  for (const contribution of contributions) for (let i = 0; i < density.length; i++) density[i] = density[i] + contribution[i];
  return { width: process.width, height: process.height, columns, rows, cellSize, density, activeLayers, interactions };
}

// src/ink-canvas.ts
var images = /* @__PURE__ */ new WeakMap();
var MAX_IMAGES = 8;
function isImmutable(process) {
  return Object.isFrozen(process) && Array.isArray(process.layers) && Object.isFrozen(process.layers) && process.layers.every((layer) => Object.isFrozen(layer) && Object.isFrozen(layer.marks) && layer.marks.every((mark2) => Object.isFrozen(mark2) && Object.isFrozen(mark2.points) && mark2.points.every(Object.isFrozen) && (mark2.clip === void 0 || Object.isFrozen(mark2.clip) && mark2.clip.every(Object.isFrozen)) && (mark2.brush === void 0 || Object.isFrozen(mark2.brush) && Object.isFrozen(mark2.brush.controls) && mark2.brush.controls.every(Object.isFrozen))));
}
function rgb(color) {
  return [1, 3, 5].map((offset) => Number.parseInt(color.slice(offset, offset + 2), 16));
}
function prepare3(process, frame2, ctx, clear) {
  let canvas;
  if (typeof OffscreenCanvas !== "undefined") canvas = new OffscreenCanvas(frame2.columns, frame2.rows);
  else if (ctx.canvas.ownerDocument) {
    canvas = ctx.canvas.ownerDocument.createElement("canvas");
    canvas.width = frame2.columns;
    canvas.height = frame2.rows;
  } else throw new Error("Ink process rendering requires a browser Canvas implementation");
  const target = canvas.getContext("2d", { willReadFrequently: true });
  if (!target) throw new Error("Unable to create ink process Canvas 2D context");
  const image = target.createImageData(frame2.columns, frame2.rows);
  const paper = rgb(process.background), ink = rgb(process.ink);
  const density = frame2.displayDensity ?? frame2.density;
  for (let index = 0; index < density.length; index++) {
    const transmission = Math.exp(-density[index]);
    for (let channel = 0; channel < 3; channel++) {
      image.data[index * 4 + channel] = clear ? Math.round(ink[channel] + (paper[channel] - ink[channel]) * transmission) : ink[channel];
    }
    image.data[index * 4 + 3] = clear ? 255 : Math.round(255 * (1 - transmission));
  }
  target.putImageData(image, 0, 0);
  return { canvas, stats: Object.freeze({
    activeLayers: frame2.activeLayers,
    interactions: frame2.interactions,
    columns: frame2.columns,
    rows: frame2.rows,
    cellSize: frame2.cellSize
  }) };
}
function renderInkProcess(ctx, process, options = {}) {
  return paintProcess(ctx, process, options, false);
}
function paintProcess(ctx, process, options, study) {
  if (!options || typeof options !== "object" || Array.isArray(options)) throw new TypeError("Ink render options must be an object");
  for (const key2 of Object.keys(options)) {
    if (!["time", "cellSize", "profile", "clear"].includes(key2)) throw new RangeError(`Unsupported ink render option: ${key2}`);
  }
  const { clear = true, profile = "classic", cellSize = 2, time } = options;
  if (typeof clear !== "boolean") throw new TypeError("clear must be boolean");
  if (profile !== "classic" && profile !== "refined") throw new RangeError("Invalid render profile");
  if (time !== void 0 && !Number.isFinite(time)) throw new RangeError("time must be finite");
  if (!Number.isFinite(cellSize) || cellSize <= 0) throw new RangeError("cellSize must be positive and finite");
  const immutable = !study && !!process && isImmutable(process);
  const phase = immutable ? process.layers.filter((layer) => layer.at <= (time ?? Infinity)).length : 0;
  const key = `${cellSize}:${phase}:${profile}:${clear}`;
  const cache2 = immutable ? images.get(process) : void 0;
  let prepared = cache2?.get(key);
  if (!prepared) {
    const rasterOptions = { profile, cellSize, ...time !== void 0 && { time } };
    const frame2 = typeof study === "string" ? rasterizeRefinedWet(process, rasterOptions, study) : study ? rasterizePaperStudy(process, rasterOptions) : rasterizeInkProcess(process, rasterOptions);
    prepared = prepare3(process, frame2, ctx, clear);
    if (immutable) {
      const frames = cache2 ?? /* @__PURE__ */ new Map();
      frames.set(key, prepared);
      if (frames.size > MAX_IMAGES) frames.delete(frames.keys().next().value);
      images.set(process, frames);
    }
  }
  ctx.save();
  try {
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.globalAlpha = 1;
    ctx.globalCompositeOperation = "source-over";
    ctx.shadowBlur = 0;
    ctx.shadowOffsetX = 0;
    ctx.shadowOffsetY = 0;
    ctx.filter = "none";
    ctx.imageSmoothingEnabled = true;
    if (clear) ctx.clearRect(0, 0, ctx.canvas.width, ctx.canvas.height);
    ctx.drawImage(prepared.canvas, 0, 0, ctx.canvas.width, ctx.canvas.height);
  } finally {
    ctx.restore();
  }
  return prepared.stats;
}

// src/canvas-layers.ts
function copyFrame(ctx, frame2) {
  ctx.save();
  try {
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.globalAlpha = 1;
    ctx.globalCompositeOperation = "source-over";
    ctx.shadowBlur = ctx.shadowOffsetX = ctx.shadowOffsetY = 0;
    ctx.filter = "none";
    ctx.clearRect(0, 0, frame2.width, frame2.height);
    ctx.drawImage(frame2, 0, 0);
  } finally {
    ctx.restore();
  }
}
function prepareCanvasLayers(layers, { maxCacheBytes = 32 * 1024 * 1024 } = {}) {
  if (!Number.isSafeInteger(maxCacheBytes) || maxCacheBytes < 0) throw new RangeError("Invalid frame cache budget");
  if (!Array.isArray(layers) || !layers[0]) throw new RangeError("Canvas layers cannot be empty");
  const { width, height } = layers[0];
  if (!(width > 0 && height > 0 && Number.isFinite(width) && Number.isFinite(height))) {
    throw new RangeError("Invalid layer dimensions");
  }
  for (const layer of layers) {
    if (!layer || layer.version !== 1 || layer.width !== width || layer.height !== height || "marks" in layer === "layers" in layer || !Array.isArray("marks" in layer ? layer.marks : layer.layers)) {
      throw new RangeError("Expected same-size scenes or ink processes");
    }
  }
  const sources = structuredClone(layers);
  const frames = /* @__PURE__ */ new Map();
  let bytes = 0;
  function evict(key) {
    const frame2 = frames.get(key);
    bytes -= frame2.width * frame2.height * 4;
    frames.delete(key);
    frame2.width = 0;
  }
  return {
    width,
    height,
    get cacheBytes() {
      return bytes;
    },
    clearCache() {
      for (const key of frames.keys()) evict(key);
    },
    render(ctx, options = {}) {
      for (const key2 of Object.keys(options)) {
        if (!["profile", "time", "paperTexture", "cellSize"].includes(key2)) {
          throw new RangeError("Unsupported canvas layer option: " + key2);
        }
      }
      const { width: w, height: h } = ctx.canvas;
      if (!w || !h) throw new RangeError("Expected nonempty target canvas");
      const { profile = "classic", time, paperTexture = 0.06, cellSize = 2 } = options;
      if (profile !== "classic" && profile !== "refined") throw new RangeError("Invalid render profile");
      if (time !== void 0 && !Number.isFinite(time)) throw new RangeError("time must be finite");
      if (!Number.isFinite(paperTexture) || paperTexture < 0 || paperTexture > 1) throw new RangeError("Invalid paperTexture");
      if (!Number.isFinite(cellSize) || cellSize <= 0) throw new RangeError("Invalid cellSize");
      const key = [w, h, profile, time, paperTexture, cellSize].join(":");
      const hit = frames.get(key);
      if (hit) {
        frames.delete(key);
        frames.set(key, hit);
        copyFrame(ctx, hit);
        return { cacheHit: true };
      }
      const size = w * h * 4;
      if (size <= maxCacheBytes) {
        while (bytes + size > maxCacheBytes || frames.size >= 4) evict(frames.keys().next().value);
      }
      const owner = "ownerDocument" in ctx.canvas ? ctx.canvas.ownerDocument : void 0;
      const frame2 = owner?.createElement("canvas") ?? new OffscreenCanvas(w, h);
      frame2.width = w;
      frame2.height = h;
      const target = frame2.getContext("2d", { willReadFrequently: true });
      if (!target) throw new Error("Unable to create Canvas 2D layer surface");
      for (const [index, source2] of sources.entries()) {
        const common = { profile, clear: index === 0, ...time === void 0 ? {} : { time } };
        if ("marks" in source2) renderCanvas(target, source2, { ...common, paperTexture });
        else renderInkProcess(target, source2, { ...common, cellSize });
      }
      copyFrame(ctx, frame2);
      if (size <= maxCacheBytes) {
        frames.set(key, frame2);
        bytes += size;
      } else frame2.width = 0;
      return { cacheHit: false };
    }
  };
}

// src/dots.ts
var SHAPES = ["round", "horizontal", "vertical", "oblique", "paired", "triple", "cluster"];
var MAX_MARKS = 1e4;
var GOLDEN_ANGLE = Math.PI * (3 - Math.sqrt(5));
function finite7(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new TypeError(`${name} must be finite`);
  return value;
}
function layout(shape2, spread2, count) {
  switch (shape2) {
    case "round":
      return [{ x: 0, y: 0, heading: 0, length: 0.4, width: 1 }];
    case "horizontal":
      return [{ x: 0, y: 0, heading: 0, length: 1.3, width: 0.58 }];
    case "vertical":
      return [{ x: 0, y: 0, heading: Math.PI / 2, length: 1.3, width: 0.58 }];
    case "oblique":
      return [{ x: 0, y: 0, heading: -Math.PI / 3, length: 1.15, width: 0.68 }];
    case "paired":
      return [-1, 1].map((side2) => ({
        x: side2 * spread2 * 0.45,
        y: 0,
        heading: Math.PI / 2 + side2 * 0.24,
        length: 0.72,
        width: 0.75
      }));
    case "triple":
      return [-1, 0, 1].map((side2) => ({
        x: side2 * spread2 * 0.52,
        y: side2 === 0 ? -spread2 * 0.3 : 0,
        heading: Math.PI / 2 + side2 * 0.35,
        length: 0.72,
        width: 0.68
      }));
    case "cluster":
      return Array.from({ length: count }, (_, index) => {
        const radius = index === 0 ? 0 : spread2 * (0.28 + 0.3 * Math.sqrt(index / Math.max(1, count - 1)));
        const theta = (index - 1) * GOLDEN_ANGLE;
        return {
          x: Math.cos(theta) * radius,
          y: Math.sin(theta) * radius,
          heading: Math.PI / 2 + Math.sin(index * 2.4) * 0.5,
          length: 0.46 + Math.cos(index * 1.7) * 0.08,
          width: 0.65 + Math.sin(index * 2.1) * 0.1
        };
      });
  }
}
function createDotMarks(positions, options = {}) {
  const {
    shape: shape2 = "round",
    size = 12,
    angle = 0,
    spread: spread2 = size * 1.3,
    count = 5,
    groupInterval = 0,
    idPrefix = "dot",
    seed: seed2 = 1,
    ...strokeOptions
  } = options;
  if (!SHAPES.includes(shape2)) throw new RangeError(`shape must be ${SHAPES.join(", ")}`);
  if (finite7(size, "size") <= 0) throw new RangeError("size must be positive");
  finite7(angle, "angle");
  if (finite7(spread2, "spread") < 0) throw new RangeError("spread must be nonnegative");
  if (finite7(groupInterval, "groupInterval") < 0) throw new RangeError("groupInterval must be nonnegative");
  if (!Number.isSafeInteger(count) || count < 1 || count > 32) throw new RangeError("count must be an integer in 1..32");
  if (options.count !== void 0 && shape2 !== "cluster") throw new RangeError("count is only configurable for cluster dots");
  if (typeof idPrefix !== "string" || !idPrefix.trim()) throw new TypeError("idPrefix must be nonempty");
  if (!Array.isArray(positions)) throw new TypeError("positions must be an array");
  const members = layout(shape2, spread2, count);
  if (positions.length * members.length > MAX_MARKS) throw new RangeError("Dot generation is limited to 10000 marks");
  const source2 = positions.map((point2, index) => {
    if (!point2 || typeof point2 !== "object") throw new TypeError(`positions[${index}] must be a point`);
    const pressure = finite7(point2.pressure ?? 1, "position.pressure");
    if (pressure < 0 || pressure > 1) throw new RangeError("position.pressure must be in 0..1");
    return { x: finite7(point2.x, "position.x"), y: finite7(point2.y, "position.y"), pressure };
  });
  const builder = createInkScene({ width: 1, height: 1, seed: seed2 });
  const validated2 = createInkScene({ width: 1, height: 1, seed: seed2 }).stroke([{ x: 0, y: 0 }, { x: 1, y: 0 }], {
    ...strokeOptions,
    seed: seed2,
    width: size
  });
  const finalStart = validated2.start + Math.max(0, source2.length - 1) * groupInterval;
  if (!Number.isFinite(finalStart + validated2.duration)) throw new RangeError("Dot group timing must remain finite");
  const cos = Math.cos(angle), sin = Math.sin(angle);
  const result = [];
  for (let group = 0; group < source2.length; group++) {
    const point2 = source2[group];
    for (let index = 0; index < members.length; index++) {
      const member = members[index];
      const markSeed = (validated2.seed ^ Math.imul(group + 1, 2654435761) ^ Math.imul(index + 1, 2246822519)) >>> 0;
      const random = createRandom(markSeed);
      const heading = member.heading + angle + (random() - 0.5) * 0.17;
      const dx = Math.cos(heading), dy = Math.sin(heading);
      const x = point2.x + cos * member.x - sin * member.y, y = point2.y + sin * member.x + cos * member.y;
      const length = size * member.length, bend = (random() - 0.5) * size * 0.045;
      const path5 = [
        { x, y, pressure: point2.pressure * 0.16 },
        { x: x + dx * length * 0.28 - dy * bend, y: y + dy * length * 0.28 + dx * bend, pressure: point2.pressure },
        { x: x + dx * length * 0.7 - dy * bend * 0.35, y: y + dy * length * 0.7 + dx * bend * 0.35, pressure: point2.pressure * 0.78 },
        { x: x + dx * length, y: y + dy * length, pressure: point2.pressure * 0.04 }
      ];
      result.push(builder.stroke(path5, {
        ...validated2,
        id: `${idPrefix}-${group + 1}-${index + 1}`,
        width: size * member.width,
        smoothing: strokeOptions.smoothing ?? "catmull-rom",
        seed: markSeed,
        start: validated2.start + group * groupInterval
      }));
    }
  }
  return Object.freeze(result);
}

// src/dot-document.ts
var GENERATOR3 = "ink-dot-contact-v1";
var MAX_DOTS = 2048;
var supportedOptions2 = /* @__PURE__ */ new Set([
  "shape",
  "size",
  "angle",
  "idPrefix",
  "interval",
  "ink",
  "opacity",
  "dryness",
  "seed",
  "clip",
  "start",
  "duration",
  "axis",
  "entry",
  "finish",
  "pressureProfile",
  "turn",
  "rhythm",
  "drag",
  "strength",
  "controls"
]);
var supportedPlacement = /* @__PURE__ */ new Set(["x", "y", "pressure", "id", "shape", "size", "angle", "controls", "start"]);
var supportedControl = /* @__PURE__ */ new Set(["at", "pressure", "side", "angle", "dryness", "inkLoad"]);
function objectFields(value, fields11, name) {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new TypeError(`${name} must be an object`);
  for (const key of Object.keys(value)) {
    if (!fields11.has(key)) throw new RangeError(`Unsupported ${name} field: ${key}`);
  }
}
function finite8(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new TypeError(`${name} must be a finite number`);
  return value;
}
function positive4(value, name) {
  finite8(value, name);
  if (value <= 0) throw new RangeError(`${name} must be greater than zero`);
  return value;
}
function nonnegative2(value, name) {
  finite8(value, name);
  if (value < 0) throw new RangeError(`${name} must be nonnegative`);
  return value;
}
function text4(value, name) {
  if (typeof value !== "string" || !value.trim()) throw new TypeError(`${name} must be a nonempty string`);
  return value;
}
function shape(value) {
  if (!["round", "horizontal", "vertical", "oblique"].includes(value)) {
    throw new RangeError("Dot shape must be round, horizontal, vertical or oblique");
  }
  return value;
}
function copyControls(controls) {
  if (!Array.isArray(controls)) throw new TypeError("Dot controls must be an array");
  for (const control of controls) objectFields(control, supportedControl, "dot control");
  return copyStrokeBrush({ version: 1, controls }).controls;
}
function assertOptions2(options) {
  objectFields(options, supportedOptions2, "dot program option");
  if (options.shape !== void 0) shape(options.shape);
  if (options.size !== void 0) positive4(options.size, "size");
  if (options.angle !== void 0) finite8(options.angle, "angle");
  if (options.interval !== void 0) nonnegative2(options.interval, "interval");
  if (options.idPrefix !== void 0) text4(options.idPrefix, "idPrefix");
  if (options.controls !== void 0) copyControls(options.controls);
}
function canonicalOptions2(options) {
  assertOptions2(options);
  const { shape: pointShape = "round", size = 24, angle = 0, idPrefix = "dot", interval = 0, ...brush } = options;
  const probe = createBrushDocument([{ x: 0, y: 0, pressure: 0 }, { x: 10, y: 0, pressure: 1 }, { x: 20, y: 0, pressure: 0 }], {
    ...brush,
    id: "dot-validation",
    width: size,
    seed: options.seed ?? 1,
    gestureModel: "local-v1",
    smoothing: "catmull-rom"
  });
  const { id: _id, width: _width, gestureModel: _model, smoothing: _smoothing, ...shared } = probe.recipe.options;
  return Object.freeze({
    ...shared,
    shape: pointShape,
    size,
    angle,
    idPrefix,
    interval,
    seed: probe.result.seed,
    start: probe.result.start
  });
}
function copyPlacements(positions) {
  if (!Array.isArray(positions) || positions.length > MAX_DOTS) throw new RangeError("A dot document supports an array of at most 2048 positions");
  return Object.freeze(positions.map((position, index) => {
    objectFields(position, supportedPlacement, "dot placement");
    const name = `positions[${index}]`;
    const copy = {
      x: finite8(position.x, `${name}.x`),
      y: finite8(position.y, `${name}.y`),
      ...position.pressure === void 0 ? {} : { pressure: finite8(position.pressure, `${name}.pressure`) },
      ...position.id === void 0 ? {} : { id: text4(position.id, `${name}.id`) },
      ...position.shape === void 0 ? {} : { shape: shape(position.shape) },
      ...position.size === void 0 ? {} : { size: positive4(position.size, `${name}.size`) },
      ...position.angle === void 0 ? {} : { angle: finite8(position.angle, `${name}.angle`) },
      ...position.start === void 0 ? {} : { start: nonnegative2(position.start, `${name}.start`) },
      ...position.controls === void 0 ? {} : { controls: copyControls(position.controls) }
    };
    if (copy.pressure !== void 0 && (copy.pressure < 0 || copy.pressure > 1)) throw new RangeError(`${name}.pressure must be in 0..1`);
    return Object.freeze(copy);
  }));
}
function hashId(id2) {
  let hash13 = 2166136261;
  for (let i = 0; i < id2.length; i++) hash13 = Math.imul(hash13 ^ id2.charCodeAt(i), 16777619);
  return hash13 >>> 0;
}
var proportions = {
  // A broad, short contact needs a shallow tip bend: tighter turns make its
  // offset edge fold back and leave artificial concentric fiber bands.
  round: { length: 0.44, width: 1, heading: 0, bend: 4e-3 },
  horizontal: { length: 1.38, width: 0.6, heading: 0, bend: 0.055 },
  vertical: { length: 1.38, width: 0.6, heading: Math.PI / 2, bend: 0.055 },
  oblique: { length: 1.18, width: 0.68, heading: -Math.PI / 3, bend: 0.075 }
};
function createContact(position, options, index) {
  const pointShape = position.shape ?? options.shape, size = position.size ?? options.size;
  const geometry = proportions[pointShape], angle = geometry.heading + options.angle + (position.angle ?? 0);
  finite8(angle, "Combined dot angle");
  const cos = Math.cos(angle), sin = Math.sin(angle), pressure = position.pressure ?? 1;
  const path5 = [
    { along: 0, across: 0, pressure: 0 },
    { along: 0.28, across: geometry.bend, pressure: 1 },
    { along: 0.7, across: geometry.bend * 0.45, pressure: 0.78 },
    { along: 1, across: 0, pressure: 0 }
  ].map((point2) => {
    const x = point2.along * geometry.length * size, y = point2.across * size;
    return { x: position.x + x * cos - y * sin, y: position.y + x * sin + y * cos, pressure: point2.pressure * pressure };
  });
  const { shape: _shape, size: _size, angle: _angle, idPrefix, interval, ...shared } = options;
  const id2 = position.id ?? `${idPrefix}-${index + 1}`;
  const start = position.start ?? options.start + index * interval;
  return createBrushDocument(path5, {
    ...shared,
    id: id2,
    width: size * geometry.width,
    seed: (options.seed ^ hashId(id2)) >>> 0,
    gestureModel: "local-v1",
    smoothing: "catmull-rom",
    start,
    ...position.controls === void 0 ? {} : { controls: position.controls }
  });
}
function createDotDocument(positions, options = {}) {
  const canonical = canonicalOptions2(options), owned = copyPlacements(positions);
  const ids = /* @__PURE__ */ new Set();
  for (const [index, position] of owned.entries()) {
    const id2 = position.id ?? `${canonical.idPrefix}-${index + 1}`;
    if (ids.has(id2)) throw new RangeError(`Duplicate dot id: ${id2}`);
    ids.add(id2);
  }
  const documents = Object.freeze(owned.map((position, index) => createContact(position, canonical, index)));
  const recipe = Object.freeze({ version: 1, generator: GENERATOR3, positions: owned, options: canonical });
  return Object.freeze({ version: 1, recipe, documents, result: Object.freeze(documents.map((document) => document.result)) });
}
function assertRecipe4(recipe) {
  if (!recipe || typeof recipe !== "object" || recipe.version !== 1) throw new RangeError("Unsupported dot recipe version");
  objectFields(recipe, /* @__PURE__ */ new Set(["version", "generator", "positions", "options"]), "dot recipe");
  if (recipe.generator !== GENERATOR3) throw new RangeError("Unsupported dot generator version");
  assertOptions2(recipe.options);
}
function compileDotRecipe(recipe) {
  assertRecipe4(recipe);
  return createDotDocument(recipe.positions, recipe.options).result;
}
function reviseDotDocument(document, patch) {
  if (!document || typeof document !== "object" || document.version !== 1) throw new RangeError("Unsupported dot document version");
  objectFields(document, /* @__PURE__ */ new Set(["version", "recipe", "result", "documents"]), "dot document");
  assertRecipe4(document.recipe);
  objectFields(patch, /* @__PURE__ */ new Set(["positions", "options"]), "dot document patch");
  if (patch.options !== void 0) assertOptions2(patch.options);
  return createDotDocument(
    patch.positions === void 0 ? document.recipe.positions : patch.positions,
    { ...document.recipe.options, ...patch.options }
  );
}

// src/cun-document.ts
var GENERATOR4 = "ink-cun-guides-v1";
var programFields2 = /* @__PURE__ */ new Set(["technique", "width", "height", "seed", "background", "ink", "strokeWidth", "dryness", "opacity", "strength"]);
var strokeFields3 = /* @__PURE__ */ new Set(["id", "points", "options"]);
var strokeOptionFields2 = /* @__PURE__ */ new Set([
  "width",
  "opacity",
  "dryness",
  "smoothing",
  "clip",
  "start",
  "duration",
  "axis",
  "entry",
  "finish",
  "pressureProfile",
  "turn",
  "rhythm",
  "drag",
  "strength",
  "controls"
]);
var pointFields2 = /* @__PURE__ */ new Set(["x", "y", "pressure"]);
var clipFields = /* @__PURE__ */ new Set(["x", "y"]);
var controlFields2 = /* @__PURE__ */ new Set(["at", "pressure", "side", "angle", "dryness", "inkLoad"]);
var defaults = {
  pima: { width: 6, dryness: 0.48, opacity: 0.74 },
  axe: { width: 26, dryness: 0.55, opacity: 0.84 },
  zhedai: { width: 13, dryness: 0.6, opacity: 0.75 },
  jiesuo: { width: 5, dryness: 0.52, opacity: 0.76 },
  luanchai: { width: 7, dryness: 0.66, opacity: 0.76 },
  niumao: { width: 3, dryness: 0.45, opacity: 0.66 },
  "cloud-study": { width: 6, dryness: 0.55, opacity: 0.74 },
  "point-study": { width: 10, dryness: 0.48, opacity: 0.8 },
  heye: { width: 7, dryness: 0.5, opacity: 0.76 }
};
function fields3(value, allowed, name) {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new TypeError(`${name} must be an object`);
  for (const key of Object.keys(value)) {
    if (!allowed.has(key)) throw new RangeError(`Unsupported ${name} field: ${key}`);
    if (value[key] === null) throw new TypeError(`${name}.${key} cannot be null`);
  }
}
function finite9(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new TypeError(`${name} must be finite`);
  return value;
}
function positive5(value, name) {
  if (finite9(value, name) <= 0) throw new RangeError(`${name} must be positive`);
  return value;
}
function unit3(value, name) {
  if (finite9(value, name) < 0 || value > 1) throw new RangeError(`${name} must be in 0..1`);
  return value;
}
function text5(value, name) {
  if (typeof value !== "string" || !value.trim()) throw new TypeError(`${name} must be a nonempty string`);
  return value;
}
function colour3(value, name) {
  if (typeof value !== "string" || !/^#[0-9a-f]{6}$/i.test(value)) throw new RangeError(`${name} must be a #RRGGBB colour`);
  return value.toLowerCase();
}
function hashText3(value) {
  let hash13 = 2166136261;
  for (let i = 0; i < value.length; i++) hash13 = Math.imul(hash13 ^ value.charCodeAt(i), 16777619);
  return hash13 >>> 0;
}
function validateProgram(options) {
  fields3(options, programFields2, "cun option");
  if (!isAuthoredCunTechnique(options.technique)) {
    throw new RangeError("Unsupported cun technique");
  }
  positive5(options.width, "width");
  positive5(options.height, "height");
  if (options.seed !== void 0 && !Number.isSafeInteger(finite9(options.seed, "seed"))) throw new RangeError("seed must be a safe integer");
  for (const key of ["background", "ink"]) if (options[key] !== void 0) colour3(options[key], key);
  if (options.strokeWidth !== void 0) positive5(options.strokeWidth, "strokeWidth");
  for (const key of ["dryness", "opacity", "strength"]) if (options[key] !== void 0) unit3(options[key], key);
}
function validateSource(source2) {
  fields3(source2, strokeFields3, "cun stroke");
  text5(source2.id, "cun stroke.id");
  if (!Array.isArray(source2.points) || source2.points.length < 2 || source2.points.length > 4096) {
    throw new RangeError("A cun source path supports 2..4096 points");
  }
  for (const point2 of source2.points) {
    fields3(point2, pointFields2, "cun point");
    finite9(point2.x, "point.x");
    finite9(point2.y, "point.y");
    if (point2.pressure !== void 0) unit3(point2.pressure, "point.pressure");
  }
  if (source2.options === void 0) return;
  fields3(source2.options, strokeOptionFields2, "cun stroke option");
  if (source2.options.clip !== void 0) {
    if (!Array.isArray(source2.options.clip) || source2.options.clip.length > 4096) throw new RangeError("cun stroke clip supports at most 4096 points");
    for (const point2 of source2.options.clip) fields3(point2, clipFields, "cun clip point");
  }
  if (source2.options.controls !== void 0) {
    if (!Array.isArray(source2.options.controls)) throw new TypeError("cun controls must be an array");
    for (const control of source2.options.controls) fields3(control, controlFields2, "cun control");
  }
}
function foldedControls(points) {
  const distances = [0];
  for (let i = 1; i < points.length; i++) distances.push(distances[i - 1] + Math.hypot(points[i].x - points[i - 1].x, points[i].y - points[i - 1].y));
  const total = distances.at(-1);
  const controls = /* @__PURE__ */ new Map([
    [0, { at: 0, pressure: 0.72, side: 0.7, angle: Math.PI / 2 }],
    [1, { at: 1, pressure: 0.26, side: 0.55, angle: Math.PI / 2 }]
  ]);
  let counted = 0;
  for (let i = 1; i < points.length - 1 && counted < 42; i++) {
    const a = points[i - 1], b = points[i], c = points[i + 1];
    const before = distances[i] - distances[i - 1], after = distances[i + 1] - distances[i];
    if (!(before > 0 && after > 0 && total > 0 && Number.isFinite(total))) continue;
    const dot = ((b.x - a.x) * (c.x - b.x) + (b.y - a.y) * (c.y - b.y)) / before / after;
    if (dot > 0.94 || dot < -0.96) continue;
    const at3 = distances[i] / total, reach = Math.min(before / total * 0.22, after / total * 0.22, 0.035);
    controls.set(at3 - reach, { at: at3 - reach, pressure: 0.54, side: 0.42, angle: Math.PI * 0.38 });
    controls.set(at3, { at: at3, pressure: 0.94, side: 0.88, angle: Math.PI * 0.6 });
    controls.set(at3 + reach, { at: at3 + reach, pressure: 0.72, side: 0.7, angle: Math.PI / 2 });
    counted++;
  }
  return [...controls.values()].sort((a, b) => a.at - b.at);
}
function contactPreset(technique, points) {
  if (technique === "pima") return {
    axis: "center",
    smoothing: "catmull-rom",
    turn: "preserve",
    finish: "open",
    controls: [
      { at: 0, pressure: 0.45, side: 0.1, angle: 1.2 },
      { at: 0.15, pressure: 0.96, side: 0.18, angle: 1.35 },
      { at: 0.56, pressure: 0.73, side: 0.26, angle: 1.55 },
      { at: 1, pressure: 0.2, side: 0.1, angle: 1.4 }
    ]
  };
  if (technique === "axe") return {
    axis: "side",
    smoothing: "linear",
    turn: "angular",
    finish: "open",
    controls: [
      { at: 0, pressure: 1, side: 0.95, angle: 1.3 },
      { at: 0.18, pressure: 1, side: 1, angle: 1.4 },
      { at: 0.62, pressure: 0.65, side: 0.84, angle: 1.8 },
      { at: 1, pressure: 0.03, side: 0.5, angle: 1.55 }
    ]
  };
  if (technique === "jiesuo") return {
    // Curvature, crossings and density are in the caller's authored guides.
    axis: "center",
    smoothing: "catmull-rom",
    turn: "preserve",
    finish: "open",
    controls: [
      { at: 0, pressure: 0.62, side: 0.06, angle: 1.4 },
      { at: 0.2, pressure: 0.92, side: 0.14, angle: 1.55 },
      { at: 0.48, pressure: 0.55, side: 0.1, angle: 1.4 },
      { at: 0.76, pressure: 0.84, side: 0.18, angle: 1.6 },
      { at: 1, pressure: 0.24, side: 0.06, angle: 1.45 }
    ]
  };
  if (technique === "luanchai") return {
    // Angular geometry keeps the author's straight/folded directions readable.
    axis: "center",
    smoothing: "linear",
    turn: "angular",
    finish: "open",
    controls: [
      { at: 0, pressure: 0.78, side: 0.12, angle: 1.45 },
      { at: 0.18, pressure: 1, side: 0.3, angle: 1.25 },
      { at: 0.46, pressure: 0.62, side: 0.08, angle: 1.5 },
      { at: 0.72, pressure: 0.94, side: 0.32, angle: 1.75 },
      { at: 1, pressure: 0.17, side: 0.04, angle: 1.5 }
    ]
  };
  if (technique === "niumao") return {
    // A fine-line contact study, without an inferred historical wrist sequence.
    axis: "center",
    smoothing: "catmull-rom",
    turn: "preserve",
    finish: "open",
    controls: [
      { at: 0, pressure: 0.32, side: 0.03, angle: 1.5 },
      { at: 0.26, pressure: 0.74, side: 0.08, angle: 1.4 },
      { at: 0.64, pressure: 0.56, side: 0.12, angle: 1.6 },
      { at: 1, pressure: 0.18, side: 0.03, angle: 1.45 }
    ]
  };
  if (technique === "cloud-study") return {
    // Shared morphology study: the caller supplies open curves, faces and overlap order.
    axis: "center",
    smoothing: "catmull-rom",
    turn: "preserve",
    finish: "open",
    controls: [
      { at: 0, pressure: 0.48, side: 0.12, angle: 1.45 },
      { at: 0.24, pressure: 0.86, side: 0.26, angle: 1.3 },
      { at: 0.52, pressure: 0.68, side: 0.44, angle: 1.75 },
      { at: 0.78, pressure: 0.83, side: 0.2, angle: 1.5 },
      { at: 1, pressure: 0.16, side: 0.08, angle: 1.4 }
    ]
  };
  if (technique === "point-study") return {
    // Contact phases on an authored short path, not a scatterer or a fixed bean stamp.
    axis: "center",
    smoothing: "catmull-rom",
    turn: "preserve",
    finish: "open",
    controls: [
      { at: 0, pressure: 0.18, side: 0.04, angle: 1.5 },
      { at: 0.28, pressure: 0.72, side: 0.18, angle: 1.4 },
      { at: 0.54, pressure: 1, side: 0.34, angle: 1.6 },
      { at: 0.78, pressure: 0.7, side: 0.18, angle: 1.55 },
      { at: 1, pressure: 0.1, side: 0.04, angle: 1.5 }
    ]
  };
  if (technique === "heye") return {
    // Branches are independent authored paths; this preset creates no parent/child topology.
    axis: "center",
    smoothing: "catmull-rom",
    turn: "preserve",
    finish: "open",
    controls: [
      { at: 0, pressure: 1, side: 0.18, angle: 1.35 },
      { at: 0.22, pressure: 0.9, side: 0.22, angle: 1.45 },
      { at: 0.55, pressure: 0.65, side: 0.16, angle: 1.5 },
      { at: 0.82, pressure: 0.36, side: 0.08, angle: 1.6 },
      { at: 1, pressure: 0.08, side: 0.03, angle: 1.45 }
    ]
  };
  return { axis: "side", smoothing: "linear", turn: "angular", finish: "preserve", controls: foldedControls(points) };
}
function createCunDocument(strokes, options) {
  validateProgram(options);
  if (!Array.isArray(strokes) || strokes.length > 512) throw new RangeError("Cun documents support at most 512 source strokes");
  const builder = createInkScene({
    width: options.width,
    height: options.height,
    seed: options.seed ?? 1,
    background: colour3(options.background ?? "#f5f2e9", "background")
  });
  const scene = builder.snapshot(), ids = /* @__PURE__ */ new Set();
  const authored = [];
  for (const source2 of strokes) {
    validateSource(source2);
    if (ids.has(source2.id)) throw new RangeError(`Duplicate cun stroke id: ${source2.id}`);
    ids.add(source2.id);
    const preset = defaults[options.technique];
    const overrides = Object.fromEntries(Object.entries(source2.options ?? {}).filter(([, value]) => value !== void 0));
    const brush = createBrushDocument(source2.points, {
      ...contactPreset(options.technique, source2.points),
      width: options.strokeWidth ?? preset.width,
      dryness: options.dryness ?? preset.dryness,
      opacity: options.opacity ?? preset.opacity,
      strength: options.strength ?? 1,
      ...overrides,
      id: source2.id,
      seed: (scene.seed ^ hashText3(source2.id)) >>> 0,
      ink: colour3(options.ink ?? "#20251f", "ink"),
      gestureModel: "local-v1"
    });
    const sparse = {};
    for (const key of Object.keys(source2.options ?? {})) {
      if (source2.options[key] !== void 0) sparse[key] = brush.recipe.options[key];
    }
    authored.push(Object.freeze({
      id: source2.id,
      points: brush.recipe.points,
      ...source2.options === void 0 ? {} : { options: Object.freeze(sparse) }
    }));
    builder.stroke(brush.result.points, brush.result);
  }
  const sparseOptions = Object.fromEntries(Object.entries(options).filter(([, value]) => value !== void 0).map(([key, value]) => [key, key === "ink" || key === "background" ? colour3(value, key) : value]));
  const recipe = Object.freeze({
    version: 1,
    generator: GENERATOR4,
    strokes: Object.freeze(authored),
    options: Object.freeze(sparseOptions)
  });
  return Object.freeze({ version: 1, recipe, result: builder.snapshot() });
}
function assertRecipe5(recipe) {
  if (!recipe || recipe.version !== 1) throw new RangeError("Unsupported cun recipe version");
  fields3(recipe, /* @__PURE__ */ new Set(["version", "generator", "strokes", "options"]), "cun recipe");
  if (recipe.generator !== GENERATOR4) throw new RangeError("Unsupported cun generator");
}
function compileCunRecipe(recipe) {
  assertRecipe5(recipe);
  return createCunDocument(recipe.strokes, recipe.options).result;
}
function reviseCunDocument(document, patch) {
  if (!document || document.version !== 1) throw new RangeError("Unsupported cun document version");
  fields3(document, /* @__PURE__ */ new Set(["version", "recipe", "result"]), "cun document");
  assertRecipe5(document.recipe);
  fields3(patch, /* @__PURE__ */ new Set(["strokes", "options"]), "cun patch");
  if (patch.options !== void 0) fields3(patch.options, programFields2, "cun option");
  return createCunDocument(
    patch.strokes === void 0 ? document.recipe.strokes : patch.strokes,
    { ...document.recipe.options, ...patch.options }
  );
}

// src/surface-cun.ts
var techniques = ["pima", "jiesuo", "niumao", "axe", "zhedai"];
function fields4(value, keys, name) {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new TypeError(`${name} must be an object`);
  for (const [key, item] of Object.entries(value)) if (!keys.includes(key) || item === null) throw new RangeError(`Unsupported ${name} field: ${key}`);
}
function finite10(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new TypeError(`${name} must be finite`);
  return value;
}
function positive6(value, name) {
  if (finite10(value, name) <= 0) throw new RangeError(`${name} must be positive`);
  return value;
}
function identity(value) {
  if (typeof value !== "string" || !value.trim()) throw new TypeError("Surface and site IDs must be nonempty");
  return value;
}
function hash7(value) {
  let h = 2166136261;
  for (let i = 0; i < value.length; i++) h = Math.imul(h ^ value.charCodeAt(i), 16777619);
  return h >>> 0;
}
function polygon2(points) {
  if (!Array.isArray(points) || points.length < 3 || points.length > 256) throw new RangeError("A surface polygon needs 3..256 vertices");
  return Object.freeze(points.map((p) => {
    fields4(p, ["x", "y"], "surface vertex");
    return Object.freeze({ x: finite10(p.x, "x"), y: finite10(p.y, "y") });
  }));
}
function path(points) {
  if (!Array.isArray(points) || points.length < 2 || points.length > 512) throw new RangeError("A surface guide needs 2..512 points");
  const owned = points.map((p) => {
    fields4(p, ["x", "y", "pressure"], "surface guide point");
    if (p.pressure !== void 0 && (finite10(p.pressure, "pressure") < 0 || p.pressure > 1)) throw new RangeError("Guide pressure must be in 0..1");
    return Object.freeze({ x: finite10(p.x, "x"), y: finite10(p.y, "y"), ...p.pressure === void 0 ? {} : { pressure: p.pressure } });
  });
  if (sampleStrokePath(owned, { spacing: Number.MAX_VALUE }).at(-1).distance <= 1e-6) throw new RangeError("Surface guides need length");
  return Object.freeze(owned);
}
function inside2(point2, vertices) {
  let hit = false;
  for (let i = 0, j = vertices.length - 1; i < vertices.length; j = i++) {
    const a = vertices[i], b = vertices[j];
    if (a.y > point2.y !== b.y > point2.y && point2.x < (b.x - a.x) * (point2.y - a.y) / (b.y - a.y) + a.x) hit = !hit;
  }
  return hit;
}
function distance(point2, vertices) {
  let nearest2 = Infinity;
  for (let i = 0; i < vertices.length; i++) {
    const a = vertices[i], b = vertices[(i + 1) % vertices.length];
    const dx = b.x - a.x, dy = b.y - a.y, d = dx * dx + dy * dy;
    const t = d > 0 ? Math.max(0, Math.min(1, ((point2.x - a.x) * dx + (point2.y - a.y) * dy) / d)) : 0;
    nearest2 = Math.min(nearest2, Math.hypot(point2.x - a.x - t * dx, point2.y - a.y - t * dy));
  }
  return nearest2;
}
function sampleAt(samples, at3) {
  const atDistance = Math.max(0, Math.min(1, at3)) * samples.at(-1).distance;
  let index = 0;
  while (index < samples.length - 2 && samples[index + 1].distance < atDistance) index++;
  const a = samples[index], b = samples[index + 1];
  const t = (atDistance - a.distance) / (b.distance - a.distance || 1);
  const nx = a.nx + (b.nx - a.nx) * t, ny = a.ny + (b.ny - a.ny) * t, norm = Math.hypot(nx, ny) || 1;
  return {
    x: a.x + (b.x - a.x) * t,
    y: a.y + (b.y - a.y) * t,
    nx: nx / norm,
    ny: ny / norm,
    distance: atDistance,
    pressure: a.pressure + (b.pressure - a.pressure) * t
  };
}
function ownedSurfaces(values) {
  if (!Array.isArray(values) || values.length < 1 || values.length > 16) throw new RangeError("Surface cun needs 1..16 surfaces");
  let count = 0;
  const ids = /* @__PURE__ */ new Set();
  return Object.freeze(values.map((source2) => {
    fields4(source2, ["id", "region", "flow", "fracture", "reserves", "sites"], "cun surface");
    const id2 = identity(source2.id);
    if (ids.has(id2)) throw new RangeError("Duplicate cun surface ID");
    ids.add(id2);
    if (!Array.isArray(source2.sites) || source2.sites.length < 1 || (count += source2.sites.length) > 512) throw new RangeError("Surface cun supports 1..512 total sites");
    const siteIds = /* @__PURE__ */ new Set();
    const sites = source2.sites.map((site) => {
      fields4(site, ["id", "at", "offset", "length", "width", "tone"], "surface cun site");
      const id3 = identity(site.id);
      if (siteIds.has(id3)) throw new RangeError("Duplicate surface site ID");
      siteIds.add(id3);
      if (finite10(site.at, "site.at") < 0 || site.at >= 1) throw new RangeError("site.at must be in 0..1, excluding 1");
      finite10(site.offset, "site.offset");
      positive6(site.length, "site.length");
      if (site.width !== void 0) positive6(site.width, "site.width");
      if (site.tone !== void 0 && !["wash", "body", "accent"].includes(site.tone)) throw new RangeError("Unknown surface tone");
      return Object.freeze({ ...site });
    });
    if (source2.reserves !== void 0 && (!Array.isArray(source2.reserves) || source2.reserves.length > 16)) throw new RangeError("Surface reserves support at most 16 polygons");
    return Object.freeze({
      id: id2,
      region: polygon2(source2.region),
      flow: path(source2.flow),
      sites: Object.freeze(sites),
      ...source2.fracture === void 0 ? {} : { fracture: path(source2.fracture) },
      ...source2.reserves === void 0 ? {} : { reserves: Object.freeze(source2.reserves.map(polygon2)) }
    });
  }));
}
function createSurfaceCunDocument(surfaces, options) {
  fields4(options, ["technique", "idPrefix", "width", "height", "seed", "background", "ink", "strokeWidth", "dryness", "opacity"], "surface cun option");
  if (!techniques.includes(options.technique)) throw new RangeError("Unsupported surface cun technique");
  const { technique, idPrefix = "surface-cun", ...sceneOptions } = options;
  identity(idPrefix);
  const checked = createStrokeGroupDocument([], sceneOptions).recipe.options;
  const owned = ownedSurfaces(surfaces), groups = [];
  const canonical = Object.freeze({ ...checked, technique, idPrefix });
  for (const surface of owned) {
    const groupId = `${idPrefix.length}:${idPrefix}/${surface.id.length}:${surface.id}`;
    const guide = technique === "axe" && surface.fracture ? surface.fracture : surface.flow;
    const length = sampleStrokePath(guide, { spacing: Number.MAX_VALUE }).at(-1).distance;
    const samples = sampleStrokePath(guide, { spacing: Math.max(length / 256, 0.01) });
    const strokes = surface.sites.map((site) => {
      const key = `${groupId}/${site.id.length}:${site.id}`;
      const noise6 = createNoise1D((checked.seed ?? 1) ^ hash7(key));
      const baseWidth = site.width ?? checked.strokeWidth ?? { pima: 3.9, jiesuo: 3.3, niumao: 1.7, axe: 15, zhedai: 7.8 }[technique];
      const span = Math.min(site.length, length * (1 - site.at));
      const count = Math.max(8, Math.min(128, Math.ceil(span / 2.4)));
      const positions = technique === "zhedai" ? [0, 0.33, 0.38, 0.49, 0.78, 0.83, 1] : Array.from({ length: count + 1 }, (_, i) => i / count);
      const points = positions.map((t) => {
        const p = sampleAt(samples, site.at + span * t / length);
        const wave = technique === "jiesuo" ? 0.74 * noise6(t * 4.3 + 13.41) + 0.26 * noise6(t * 9.7 + 63.2) : noise6(t * 1.7 + 13.41);
        let cross2 = site.offset + wave * span * (technique === "jiesuo" ? 0.11 : technique === "niumao" ? 0.055 : 0.025);
        if (technique === "pima" || technique === "jiesuo" || technique === "niumao") cross2 += noise6(t * 22.7 + 93.4) * Math.min(0.38, baseWidth * 0.12);
        if (technique === "zhedai") cross2 = site.offset + span * (t < 0.38 ? 0 : t < 0.49 ? (t - 0.38) / 0.11 * 0.2 : 0.2);
        if (technique === "axe") cross2 += span * 0.18 * t;
        const position = { x: p.x + p.nx * cross2, y: p.y + p.ny * cross2 };
        const reserve = (surface.reserves ?? []).some((region) => inside2(position, region) || distance(position, region) < baseWidth * 1.2);
        const profile = 0.22 + 0.7 * Math.pow(Math.max(0, 4 * t * (1 - t)), 0.65);
        const pressure = t === 1 || reserve || !inside2(position, surface.region) ? 0 : p.pressure * profile * (0.86 + noise6(t * 7.1 + 43.2) * 0.16);
        return { ...position, pressure };
      });
      const tone2 = site.tone ?? "body";
      const opacity = { wash: 0.24, body: 0.53, accent: 0.88 }[tone2] * (checked.opacity ?? 1);
      const dryness = checked.dryness ?? (tone2 === "wash" ? 0.77 : technique === "axe" ? 0.65 : 0.55);
      return { id: site.id, points, options: {
        width: baseWidth,
        opacity,
        dryness,
        clip: surface.region,
        start: 0,
        duration: 0,
        ...technique === "zhedai" ? { smoothing: "linear", turn: "preserve" } : {}
      } };
    });
    const cun = createCunDocument(strokes, {
      width: checked.width,
      height: checked.height,
      technique,
      seed: checked.seed ?? 1,
      background: checked.background ?? "#f5f2e9",
      ink: checked.ink ?? "#252820"
    });
    groups.push({ id: groupId, role: "mark", strokes: cun.result.marks.filter((mark2) => mark2.kind === "stroke").map((mark2) => ({
      id: mark2.id,
      points: mark2.points,
      options: {
        width: mark2.width,
        opacity: mark2.opacity,
        dryness: mark2.dryness,
        ink: mark2.ink,
        smoothing: mark2.smoothing ?? "linear",
        axis: "center",
        gestureModel: "local-v1",
        start: 0,
        duration: 0,
        ...mark2.brush ? { controls: mark2.brush.controls } : {},
        ...mark2.clip ? { clip: mark2.clip } : {}
      }
    })) });
  }
  const result = createStrokeGroupDocument(groups, checked);
  const recipe = Object.freeze({ version: 1, generator: "ink-surface-cun-v1", surfaces: owned, options: canonical });
  return Object.freeze({ version: 1, recipe, groups: result.recipe.groups, result: result.result });
}
function compileSurfaceCunRecipe(recipe) {
  fields4(recipe, ["version", "generator", "surfaces", "options"], "surface cun recipe");
  if (recipe.version !== 1 || recipe.generator !== "ink-surface-cun-v1") throw new RangeError("Unsupported surface cun recipe");
  return createSurfaceCunDocument(recipe.surfaces, recipe.options).result;
}
function reviseSurfaceCunDocument(document, patch) {
  fields4(document, ["version", "recipe", "groups", "result"], "surface cun document");
  if (document.version !== 1) throw new RangeError("Unsupported surface cun document");
  fields4(patch, ["surfaces", "options"], "surface cun patch");
  compileSurfaceCunRecipe(document.recipe);
  return createSurfaceCunDocument(patch.surfaces ?? document.recipe.surfaces, { ...document.recipe.options, ...patch.options });
}

// src/point-texture.ts
var GENERATOR5 = "ink-point-texture-v1";
var optionFields = ["width", "height", "seed", "background", "ink", "dryness", "opacity", "idPrefix"];
var techniqueNames = ["rain", "bean", "nail", "mi", "moss"];
function fields5(value, allowed, name) {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new TypeError(`${name} must be an object`);
  for (const [key, item] of Object.entries(value)) if (!allowed.includes(key) || item === null) throw new RangeError(`Unsupported ${name} field: ${key}`);
}
function finite11(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new TypeError(`${name} must be finite`);
  return value;
}
function range2(value, min, max, name) {
  if (finite11(value, name) < min || value > max) throw new RangeError(`${name} must be in ${min}..${max}`);
  return value;
}
function positive7(value, name) {
  if (finite11(value, name) <= 0) throw new RangeError(`${name} must be positive`);
  return value;
}
function id(value) {
  if (typeof value !== "string" || !value.trim()) throw new TypeError("Point texture IDs must be nonempty");
  return value;
}
function hash8(text9) {
  let n = 2166136261;
  for (let i = 0; i < text9.length; i++) n = Math.imul(n ^ text9.charCodeAt(i), 16777619);
  return n >>> 0;
}
function path2(input, pressure, minimum = 2) {
  if (!Array.isArray(input) || input.length < minimum || input.length > 1024) throw new RangeError(`Point texture paths need ${minimum}..1024 vertices`);
  return Object.freeze(input.map((point2) => {
    fields5(point2, pressure ? ["x", "y", "pressure"] : ["x", "y"], "point texture vertex");
    return Object.freeze({
      x: finite11(point2.x, "x"),
      y: finite11(point2.y, "y"),
      ...point2.pressure === void 0 ? {} : { pressure: range2(point2.pressure, 0, 1, "pressure") }
    });
  }));
}
function ownFeatures(input) {
  if (!Array.isArray(input) || input.length > 16) throw new RangeError("Point textures support at most 16 features");
  const featureIds = /* @__PURE__ */ new Set();
  let sites = 0, strokes = 0;
  return Object.freeze(input.map((feature) => {
    fields5(feature, ["id", "technique", "guide", "sites", "side", "direction", "clip", "reserves"], "point texture feature");
    id(feature.id);
    if (featureIds.has(feature.id)) throw new RangeError("Duplicate point texture feature ID");
    featureIds.add(feature.id);
    if (!techniqueNames.includes(feature.technique)) throw new RangeError("Unknown point texture technique");
    if (feature.side !== void 0 && feature.side !== -1 && feature.side !== 1) throw new RangeError("side must be -1 or 1");
    const guide = path2(feature.guide, true);
    if (sampleStrokePath(guide, { spacing: Number.MAX_VALUE }).at(-1).distance <= 1e-8) throw new RangeError("Point texture guide needs nonzero length");
    if (!Array.isArray(feature.sites)) throw new TypeError("Point texture sites must be an array");
    sites += feature.sites.length;
    if (sites > 48) throw new RangeError("Point textures support at most 48 sites");
    const siteIds = /* @__PURE__ */ new Set();
    const ownedSites = Object.freeze(feature.sites.map((site) => {
      fields5(site, ["id", "at", "count", "size", "spread", "offset", "opacity"], "point texture site");
      id(site.id);
      if (siteIds.has(site.id)) throw new RangeError("Duplicate point texture site ID");
      siteIds.add(site.id);
      range2(site.at, 0, 1, "site.at");
      range2(site.count, 1, 20, "site.count");
      if (!Number.isInteger(site.count)) throw new RangeError("site.count must be an integer");
      positive7(site.size, "site.size");
      range2(site.spread, 0, 1e6, "site.spread");
      if (site.offset !== void 0) finite11(site.offset, "site.offset");
      if (site.opacity !== void 0) range2(site.opacity, 0, 1, "site.opacity");
      strokes += site.count * (feature.technique === "mi" ? 3 : 1);
      if (strokes > 512) throw new RangeError("Point textures exceed 512 strokes");
      return Object.freeze({ ...site });
    }));
    let direction;
    if (feature.direction !== void 0) {
      fields5(feature.direction, ["x", "y"], "point texture direction");
      direction = Object.freeze({ x: finite11(feature.direction.x, "direction.x"), y: finite11(feature.direction.y, "direction.y") });
      const magnitude = Math.hypot(direction.x, direction.y);
      if (!Number.isFinite(magnitude) || magnitude <= 1e-8) throw new RangeError("direction must have finite nonzero magnitude");
    }
    if (feature.reserves !== void 0 && (!Array.isArray(feature.reserves) || feature.reserves.length > 8)) throw new RangeError("At most 8 paper reserves per feature");
    return Object.freeze({
      id: feature.id,
      technique: feature.technique,
      guide,
      sites: ownedSites,
      ...feature.side === void 0 ? {} : { side: feature.side },
      ...direction ? { direction } : {},
      ...feature.clip === void 0 ? {} : { clip: path2(feature.clip, false, 3) },
      ...feature.reserves === void 0 ? {} : { reserves: Object.freeze(feature.reserves.map((p) => path2(p, false, 3))) }
    });
  }));
}
function station(samples, at3) {
  const target = samples.at(-1).distance * Math.max(0, Math.min(1, at3));
  let i = 0;
  while (i < samples.length - 2 && samples[i + 1].distance < target) i++;
  const a = samples[i], b = samples[i + 1], t = (target - a.distance) / (b.distance - a.distance);
  const nx = a.nx * (1 - t) + b.nx * t, ny = a.ny * (1 - t) + b.ny * t, m = Math.hypot(nx, ny) || 1;
  return { ...a, x: a.x * (1 - t) + b.x * t, y: a.y * (1 - t) + b.y * t, pressure: a.pressure * (1 - t) + b.pressure * t, nx: nx / m, ny: ny / m };
}
function inside3(point2, polygon5) {
  let hit = false;
  for (let i = 0, j = polygon5.length - 1; i < polygon5.length; j = i++) {
    const a = polygon5[i], b = polygon5[j];
    if (a.y > point2.y !== b.y > point2.y && point2.x < (b.x - a.x) * (point2.y - a.y) / (b.y - a.y) + a.x) hit = !hit;
  }
  return hit;
}
function distance2(point2, a, b) {
  const dx = b.x - a.x, dy = b.y - a.y, d = dx * dx + dy * dy;
  const t = d === 0 ? 0 : Math.max(0, Math.min(1, ((point2.x - a.x) * dx + (point2.y - a.y) * dy) / d));
  return Math.hypot(point2.x - a.x - dx * t, point2.y - a.y - dy * t);
}
function blocked(point2, radius, reserves) {
  return (reserves ?? []).some((polygon5) => inside3(point2, polygon5) || polygon5.some((a, i) => distance2(point2, a, polygon5[(i + 1) % polygon5.length]) < radius));
}
function createPointTextureDocument(features, options) {
  fields5(options, optionFields, "point texture option");
  const { idPrefix = "point-texture", ...common } = options;
  id(idPrefix);
  const sceneOptions = createStrokeGroupDocument([], common).recipe.options;
  const owned = ownFeatures(features), groups = [];
  for (const feature of owned) {
    const length = sampleStrokePath(feature.guide, { spacing: Number.MAX_VALUE }).at(-1).distance;
    const samples = sampleStrokePath(feature.guide, { spacing: length / 128 });
    for (const site of feature.sites) {
      const key = `${idPrefix.length}:${idPrefix}/${feature.id.length}:${feature.id}/${site.id.length}:${site.id}`;
      const strokes = [], occupied = [];
      for (let i = 0; i < site.count; i++) {
        const random = createRandom((sceneOptions.seed ?? 1) ^ hash8(key + "/" + i));
        const size = site.size * (i === 0 ? 1.12 : 0.65 + random() * 0.45);
        const side2 = feature.side ?? 1;
        let p, origin, best = -1;
        for (let attempt = 0; attempt < (i === 0 ? 1 : 20); attempt++) {
          const along = i === 0 ? 0 : (random() + random() - 1) * site.spread;
          const candidate = station(samples, site.at + along / length);
          const depth = (random() + random() - 1) * site.spread * 0.58;
          const normal = (site.offset ?? (feature.technique === "moss" ? size * 0.35 * side2 : 0)) + (i === 0 ? 0 : feature.technique === "moss" ? Math.abs(depth) * side2 * 0.45 : depth);
          const point2 = { x: candidate.x + candidate.nx * normal, y: candidate.y + candidate.ny * normal };
          if (feature.clip && !inside3(point2, feature.clip) || blocked(point2, size * 3, feature.reserves)) continue;
          const separation = occupied.length ? Math.min(...occupied.map((other) => Math.hypot(other.x - point2.x, other.y - point2.y))) : Infinity;
          if (separation > best) {
            best = separation;
            origin = point2;
            p = candidate;
          }
          if (separation > size * (feature.technique === "mi" ? 0.75 : 0.85)) break;
        }
        if (!origin || !p) continue;
        occupied.push(origin);
        const axis = feature.direction ?? (feature.technique === "moss" ? { x: p.nx * side2, y: p.ny * side2 } : { x: p.ny, y: -p.nx });
        const angle = (random() - 0.5) * 0.38, mag = Math.hypot(axis.x, axis.y);
        const tx = (axis.x * Math.cos(angle) - axis.y * Math.sin(angle)) / mag, ty = (axis.x * Math.sin(angle) + axis.y * Math.cos(angle)) / mag;
        const local = (x, y, pressure) => ({ x: origin.x + tx * x - ty * y, y: origin.y + ty * x + tx * y, pressure: pressure * p.pressure });
        const technique = feature.technique, wet = technique === "mi";
        const parts = wet ? 3 : 1;
        for (let part = 0; part < parts; part++) {
          const width = size * (technique === "rain" ? 0.57 : technique === "bean" ? 0.86 : technique === "nail" ? 0.7 : technique === "moss" ? 0.92 : 0.88) * (part ? 0.67 + random() * 0.22 : 1);
          const reach = size * (technique === "rain" ? 1.15 : technique === "bean" ? 0.74 : technique === "nail" ? 1.85 : technique === "moss" ? 0.42 : 1.72);
          const shift = part === 0 ? 0 : (part === 1 ? -0.22 : 0.28) * size;
          const across = part === 0 ? 0 : (part === 1 ? 0.16 : -0.16) * size;
          const points = wet ? [local(shift, across, 0.78), local(shift + reach * 0.48, across + size * 0.025, 1), local(shift + reach, across, 0.82)] : technique === "moss" ? [local(0, 0, 0.58), local(reach * 0.43, size * 0.05, 1), local(reach, size * 0.02, 0.56)] : technique === "nail" ? [local(0, 0, 0.97), local(reach * 0.15, size * 0.12, 0.86), local(reach * 0.55, size * 0.16, 0.48), local(reach, size * 0.2, 0)] : [local(0, 0, 0.15), local(reach * 0.25, size * 0.06, 0.79), local(reach * 0.62, -size * 0.025, 0.98), local(reach, size * 0.03, 0.06)];
          const opacity = (sceneOptions.opacity ?? 1) * (site.opacity ?? 0.8) * (i === 0 ? 1 : 0.48 + random() * 0.38) * (part ? 0.58 : 1);
          strokes.push({ id: `dot-${i}/part-${part}`, points, options: {
            width,
            ink: sceneOptions.ink ?? "#283027",
            opacity,
            dryness: sceneOptions.dryness ?? (wet ? 0.08 : technique === "moss" ? 0.61 : technique === "nail" ? 0.64 : 0.42),
            axis: technique === "nail" ? "side" : "center",
            smoothing: technique === "nail" ? "linear" : "catmull-rom",
            duration: 0,
            gestureModel: "local-v1",
            finish: "preserve",
            ...feature.clip ? { clip: feature.clip } : {}
          } });
        }
      }
      if (strokes.length) groups.push({ id: key, role: "mark", strokes });
    }
  }
  const compiled = createStrokeGroupDocument(groups, sceneOptions);
  const recipe = Object.freeze({
    version: 1,
    generator: GENERATOR5,
    features: owned,
    options: Object.freeze({ ...sceneOptions, idPrefix })
  });
  return Object.freeze({ version: 1, recipe, groups: compiled.recipe.groups, result: compiled.result });
}
function compilePointTextureRecipe(recipe) {
  fields5(recipe, ["version", "generator", "features", "options"], "point texture recipe");
  if (recipe.version !== 1 || recipe.generator !== GENERATOR5) throw new RangeError("Unsupported point texture recipe");
  return createPointTextureDocument(recipe.features, recipe.options).result;
}
function revisePointTextureDocument(document, patch) {
  fields5(document, ["version", "recipe", "groups", "result"], "point texture document");
  if (document.version !== 1) throw new RangeError("Unsupported point texture document");
  compilePointTextureRecipe(document.recipe);
  fields5(patch, ["features", "options"], "point texture patch");
  return createPointTextureDocument(patch.features ?? document.recipe.features, { ...document.recipe.options, ...patch.options });
}

// src/water-process.ts
var GENERATOR6 = "water-event-process-v1";
var commonFields = ["kind", "id", "water", "at", "dryAfter", "mode", "strokes", "edgeSoftness", "edgeDeposit", "edgeWidth"];
var inkFields = /* @__PURE__ */ new Set([...commonFields, "concentration"]);
var waterFields = /* @__PURE__ */ new Set([...commonFields, "droplets"]);
var optionFields2 = /* @__PURE__ */ new Set(["width", "height", "seed", "background", "ink", "wetModel"]);
var dropletFields = /* @__PURE__ */ new Set(["id", "x", "y", "radius"]);
function fields6(value, allowed, name) {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new TypeError(`${name} must be an object`);
  for (const key of Object.keys(value)) if (!allowed.has(key)) throw new RangeError(`Unsupported ${name} field: ${key}`);
}
function finite12(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new TypeError(`${name} must be finite`);
  return value;
}
function droplet(source2, ids) {
  fields6(source2, dropletFields, "water droplet");
  if (typeof source2.id !== "string" || !source2.id.trim()) throw new TypeError("water droplet.id must be a nonempty string");
  if (ids.has(source2.id)) throw new RangeError(`Duplicate water droplet id: ${source2.id}`);
  ids.add(source2.id);
  const x = finite12(source2.x, "water droplet.x"), y = finite12(source2.y, "water droplet.y");
  const radius = finite12(source2.radius, "water droplet.radius");
  if (radius <= 0 || !Number.isFinite(radius * 2)) throw new RangeError("water droplet.radius must have a positive finite diameter");
  return Object.freeze({ id: source2.id, x, y, radius });
}
function dropContact(source2) {
  const extent = Math.max(1e-6, source2.radius * 1e-4);
  const left = finite12(source2.x - extent, "water droplet left extent");
  const right = finite12(source2.x + extent, "water droplet right extent");
  return {
    points: [{ x: left, y: source2.y, pressure: 1 }, { x: right, y: source2.y, pressure: 1 }],
    options: {
      id: `drop:${source2.id}`,
      width: source2.radius * 2,
      opacity: 1,
      dryness: 0,
      axis: "center",
      smoothing: "linear"
    }
  };
}
function createWaterProcessDocument(events, options) {
  if (!Array.isArray(events) || events.length > 32) throw new RangeError("Water processes support at most 32 events");
  const layers = [], dropsByEvent = [];
  let contacts = 0;
  for (const source2 of events) {
    if (!source2 || source2.kind !== "ink" && source2.kind !== "water") throw new RangeError("Water event kind must be ink or water");
    fields6(source2, source2.kind === "ink" ? inkFields : waterFields, "water event");
    for (const key of ["concentration", "water", "at", "dryAfter", "mode", "edgeSoftness", "edgeDeposit", "edgeWidth"]) {
      if (key in source2 && source2[key] === null) throw new TypeError(`water event.${key} cannot be null`);
    }
    if (source2.kind === "ink" && !Array.isArray(source2.strokes)) throw new TypeError("Ink events require a strokes array");
    if (source2.strokes !== void 0 && !Array.isArray(source2.strokes)) throw new TypeError("Water event strokes must be an array");
    const rawDrops = source2.kind === "water" ? source2.droplets : void 0;
    if (rawDrops !== void 0 && !Array.isArray(rawDrops)) throw new TypeError("Water event droplets must be an array");
    contacts += (source2.strokes?.length ?? 0) + (rawDrops?.length ?? 0);
    if (contacts > 512) throw new RangeError("Water processes support at most 512 stroke and droplet contacts");
    if (source2.kind === "water" && (source2.strokes?.length ?? 0) + (rawDrops?.length ?? 0) === 0) {
      throw new RangeError("Clear water events require at least one stroke or droplet contact");
    }
    const ids = /* @__PURE__ */ new Set();
    const drops = rawDrops === void 0 ? void 0 : Object.freeze(rawDrops.map((value) => droplet(value, ids)));
    dropsByEvent.push(drops);
    layers.push({
      id: source2.id,
      strokes: [...source2.strokes ?? [], ...drops?.map(dropContact) ?? []],
      concentration: source2.kind === "water" ? 0 : source2.concentration ?? 0.5,
      water: source2.water ?? (source2.kind === "water" ? 1 : 0.5),
      at: source2.at ?? 0,
      dryAfter: source2.dryAfter ?? 2,
      mode: source2.mode ?? "wet-mix",
      ...source2.edgeSoftness === void 0 ? {} : { edgeSoftness: source2.edgeSoftness },
      ...source2.edgeDeposit === void 0 ? {} : { edgeDeposit: source2.edgeDeposit },
      ...source2.edgeWidth === void 0 ? {} : { edgeWidth: source2.edgeWidth }
    });
  }
  const compiled = createInkProcessDocument(layers, options);
  const authored = events.map((source2, index) => {
    const owned = compiled.recipe.layers[index];
    const sparse = { kind: source2.kind, id: owned.id };
    if (source2.strokes !== void 0) sparse.strokes = Object.freeze(owned.strokes.slice(0, source2.strokes.length));
    if (source2.kind === "water" && source2.droplets !== void 0) sparse.droplets = dropsByEvent[index];
    for (const key of ["concentration", "water", "at", "dryAfter", "mode", "edgeSoftness", "edgeDeposit", "edgeWidth"]) {
      if (key in source2 && source2[key] !== void 0) sparse[key] = owned[key];
    }
    return Object.freeze(sparse);
  });
  const recipe = Object.freeze({
    version: 1,
    generator: GENERATOR6,
    events: Object.freeze(authored),
    options: compiled.recipe.options
  });
  return Object.freeze({ version: 1, recipe, result: compiled.result });
}
function assertRecipe6(recipe) {
  if (!recipe || recipe.version !== 1) throw new RangeError("Unsupported water process recipe version");
  fields6(recipe, /* @__PURE__ */ new Set(["version", "generator", "events", "options"]), "water process recipe");
  if (recipe.generator !== GENERATOR6) throw new RangeError("Unsupported water process generator");
}
function compileWaterProcessRecipe(recipe) {
  assertRecipe6(recipe);
  return createWaterProcessDocument(recipe.events, recipe.options).result;
}
function reviseWaterProcessDocument(document, patch) {
  if (!document || document.version !== 1) throw new RangeError("Unsupported water process document version");
  fields6(document, /* @__PURE__ */ new Set(["version", "recipe", "result"]), "water process document");
  assertRecipe6(document.recipe);
  fields6(patch, /* @__PURE__ */ new Set(["events", "options"]), "water process patch");
  if (patch.options !== void 0) fields6(patch.options, optionFields2, "water process option");
  return createWaterProcessDocument(
    patch.events === void 0 ? document.recipe.events : patch.events,
    { ...document.recipe.options, ...patch.options }
  );
}

// src/rock-texture.ts
var clamp7 = (value, low = 0, high = 1) => Math.max(low, Math.min(high, value));
function hash9(value) {
  let result = 2166136261;
  for (let i = 0; i < value.length; i++) result = Math.imul(result ^ value.charCodeAt(i), 16777619);
  return result >>> 0;
}
function frame(face) {
  const xs = face.region.map((p) => p.x), ys = face.region.map((p) => p.y);
  const left = Math.min(...xs), top = Math.min(...ys);
  const width = Math.max(...xs) - left, height = Math.max(...ys) - top;
  return {
    left,
    top,
    width,
    height,
    scale: Math.max(width, height),
    center: {
      x: face.region.reduce((sum, p) => sum + p.x, 0) / face.region.length,
      y: face.region.reduce((sum, p) => sum + p.y, 0) / face.region.length
    }
  };
}
function nearest(point2, path5) {
  let best, distance3 = Infinity;
  for (let i = 1; i < path5.length; i++) {
    const a = path5[i - 1], b = path5[i], dx = b.x - a.x, dy = b.y - a.y, length = Math.hypot(dx, dy);
    if (length <= 1e-10) continue;
    const t = clamp7(((point2.x - a.x) * dx + (point2.y - a.y) * dy) / length ** 2);
    const x = a.x + dx * t, y = a.y + dy * t, d = Math.hypot(point2.x - x, point2.y - y);
    if (d < distance3) {
      distance3 = d;
      best = { x, y, tx: dx / length, ty: dy / length };
    }
  }
  if (!best) throw new RangeError("Rock texture flow needs a nonzero path");
  return best;
}
function at2(path5, fraction) {
  const lengths = path5.slice(1).map((p, i) => Math.hypot(p.x - path5[i].x, p.y - path5[i].y));
  const total = lengths.reduce((sum, length) => sum + length, 0);
  let distance3 = total * fraction;
  for (let i = 0; i < lengths.length; i++) {
    const length = lengths[i];
    if (length <= 1e-10) continue;
    if (distance3 <= length || i === lengths.length - 1) {
      const a = path5[i], b = path5[i + 1], t = clamp7(distance3 / length);
      return {
        x: a.x + (b.x - a.x) * t,
        y: a.y + (b.y - a.y) * t,
        tx: (b.x - a.x) / length,
        ty: (b.y - a.y) / length
      };
    }
    distance3 -= length;
  }
  return nearest(path5.at(-1), path5);
}
function pointSegmentDistance(p, a, b) {
  const dx = b.x - a.x, dy = b.y - a.y, size = dx * dx + dy * dy;
  const t = size > 0 ? clamp7(((p.x - a.x) * dx + (p.y - a.y) * dy) / size) : 0;
  return Math.hypot(p.x - a.x - dx * t, p.y - a.y - dy * t);
}
function cross(a, b, p) {
  return (b.x - a.x) * (p.y - a.y) - (b.y - a.y) * (p.x - a.x);
}
function segmentDistance(a, b, c, d) {
  if (cross(a, b, c) * cross(a, b, d) <= 0 && cross(c, d, a) * cross(c, d, b) <= 0 && Math.max(Math.min(a.x, b.x), Math.min(c.x, d.x)) <= Math.min(Math.max(a.x, b.x), Math.max(c.x, d.x)) && Math.max(Math.min(a.y, b.y), Math.min(c.y, d.y)) <= Math.min(Math.max(a.y, b.y), Math.max(c.y, d.y))) return 0;
  return Math.min(
    pointSegmentDistance(a, c, d),
    pointSegmentDistance(b, c, d),
    pointSegmentDistance(c, a, b),
    pointSegmentDistance(d, a, b)
  );
}
function outsideReserves(point2, face) {
  return !(face.reserves ?? []).some((region) => pointInPolygon(point2, region));
}
function clearsRockReserves(points, width, reserves = []) {
  const clearance = width * 2.2;
  for (const region of reserves) {
    if (points.some((p) => pointInPolygon(p, region))) return false;
    for (let i = 1; i < points.length; i++) for (let j = 0; j < region.length; j++)
      if (segmentDistance(points[i - 1], points[i], region[j], region[(j + 1) % region.length]) < clearance) return false;
  }
  return true;
}
function available(points, width, face) {
  return points.length >= 3 && clearsRockReserves(points, width, face.reserves) && Math.hypot(points.at(-1).x - points[0].x, points.at(-1).y - points[0].y) > width * 0.55;
}
function inset(point2, face, box) {
  let p = { ...point2 };
  for (let attempt = 0; attempt < 7; attempt++) {
    if (pointInPolygon(p, face.region) && outsideReserves(p, face)) return p;
    p = { x: p.x * 0.78 + box.center.x * 0.22, y: p.y * 0.78 + box.center.y * 0.22 };
  }
  return void 0;
}
function flowStart(face, box, fraction, across) {
  const p = at2(face.flow, fraction), span = Math.abs(p.ty) * box.width + Math.abs(p.tx) * box.height;
  return inset({ x: p.x - p.ty * span * across, y: p.y + p.tx * span * across }, face, box);
}
function localRidges(structure, face, box) {
  return structure.ridges.filter((line) => line.points.some((p) => pointInPolygon(p, face.region) || face.region.some((a, i) => pointSegmentDistance(p, a, face.region[(i + 1) % face.region.length]) < box.scale * 0.025)));
}
function startNearFracture(fractures, face, box, random) {
  if (!fractures.length) return void 0;
  const line = fractures[Math.floor(random() * fractures.length)];
  const p = at2(line.points, 0.08 + random() * 0.82), dx = box.center.x - p.x, dy = box.center.y - p.y;
  const size = Math.hypot(dx, dy) || 1, inset2 = box.scale * (0.025 + random() * 0.07);
  const point2 = { x: p.x + dx / size * inset2, y: p.y + dy / size * inset2 };
  return pointInPolygon(point2, face.region) && outsideReserves(point2, face) ? point2 : void 0;
}
function trace(face, origin, length, width, seed2, technique, lean, curveSeed = seed2) {
  const noise6 = createNoise1D(seed2), curve = createNoise1D(curveSeed), count = technique === "axe" ? 9 : 28;
  const step = length / count, points = [], phase = 12.71;
  let base = { ...origin };
  for (let i = 0; i <= count; i++) {
    const t = i / count, field = nearest(base, face.flow), c = Math.cos(lean), s = Math.sin(lean);
    const tx = field.tx * c - field.ty * s, ty = field.tx * s + field.ty * c;
    const wiggle = technique === "axe" ? noise6(t * 2.7 + phase) * width * 0.08 : (curve(t * 2.1 + phase) - curve(phase)) * length * 0.15 + (noise6(t * 6.3 + 43.27) - noise6(43.27)) * length * 0.025;
    const p = { x: base.x - ty * wiggle, y: base.y + tx * wiggle };
    if (!pointInPolygon(p, face.region)) break;
    const pressure = technique === "axe" ? (0.98 - 0.72 * t ** 1.8) * (0.93 + 0.07 * noise6(t * 6.7 + 22.4)) : (0.46 + 0.43 * (1 - t) ** 0.55) * (0.87 + 0.13 * noise6(t * 7.6 + 41.7));
    points.push({ ...p, pressure: clamp7(pressure) });
    base = { x: base.x + tx * step, y: base.y + ty * step };
  }
  if (points.length > 1) {
    const last = points.at(-1);
    points[points.length - 1] = { ...last, pressure: 0 };
  }
  return points;
}
function tone(face, index) {
  if (face.tone === "light") return index % 4 === 0 ? "body" : "wash";
  if (face.tone === "dark") return index % 5 === 0 ? "wash" : index % 3 === 0 ? "accent" : "body";
  return index % 4 === 0 ? "wash" : index % 7 === 0 ? "accent" : "body";
}
function source(id2, points, width, inkTone, face, technique) {
  return { id: id2, points, options: {
    width,
    opacity: { wash: 0.19, body: 0.51, accent: 0.83 }[inkTone],
    dryness: inkTone === "wash" ? 0.68 : technique === "axe" ? 0.4 : 0.48,
    smoothing: technique === "axe" ? "linear" : "catmull-rom",
    duration: 0,
    clip: face.region
  } };
}
function ordinary(strokes, options, seed2) {
  if (!strokes.length) return [];
  const compiled = createCunDocument(strokes, { technique: options.technique, width: 1, height: 1, seed: seed2, ink: options.ink });
  return compiled.result.marks.filter((mark2) => mark2.kind === "stroke").map((mark2) => ({
    id: mark2.id,
    points: mark2.points,
    options: {
      width: mark2.width,
      opacity: mark2.opacity,
      dryness: mark2.dryness,
      ink: mark2.ink,
      axis: "center",
      gestureModel: "local-v1",
      smoothing: mark2.smoothing ?? "linear",
      duration: 0,
      ...mark2.brush ? { controls: mark2.brush.controls } : {},
      ...mark2.clip ? { clip: mark2.clip } : {}
    }
  }));
}
function generateRockTexture(structure, options) {
  if (structure.faces.length > 8) throw new RangeError("Rock texture supports at most 8 faces");
  if (!Number.isInteger(options.detail) || options.detail < 1 || options.detail > 3) throw new RangeError("Rock detail must be 1..3");
  const groups = [];
  for (const face of structure.faces) {
    const id2 = `${options.idPrefix.length}:${options.idPrefix}/face/${face.id.length}:${face.id}`;
    const seed2 = (options.seed ^ hash9(id2)) >>> 0, box = frame(face);
    const ridges = localRidges(structure, face, box), fractures = [...ridges, ...face.fractures ?? []];
    const target = face.tone === "light" ? options.detail + 1 : face.tone === "dark" ? 6 + options.detail * 4 : 4 + options.detail * 3;
    const strokes = [], principal = [];
    const primaryCount = face.tone === "light" ? 1 : options.technique === "axe" ? options.detail + 1 : 4;
    for (let i = 0; i < target; i++) {
      const key = `contact-${i}`, random = createRandom(seed2 ^ hash9(key));
      const primary = i < primaryCount;
      const width = box.scale * (options.technique === "axe" ? primary ? 0.09 + random() * 0.08 : 0.028 + random() * 0.055 : primary ? 0.014 + random() * 9e-3 : 9e-3 + random() * 0.01);
      const length = box.scale * (options.technique === "axe" ? primary ? 0.43 + random() * 0.23 : 0.1 + random() * 0.25 : primary ? 0.57 + random() * 0.3 : 0.13 + random() * 0.32);
      const inkTone = face.tone === "light" ? "wash" : primary ? i === 0 && face.tone === "dark" ? "accent" : "body" : tone(face, i);
      let points = [];
      for (let attempt = 0; attempt < 10; attempt++) {
        let p;
        if (!primary && principal.length) {
          const parent = principal[(i - primaryCount) % principal.length];
          const q = parent[Math.floor((0.16 + random() * 0.52) * (parent.length - 1))];
          const direction = nearest(q, face.flow), side2 = (i % 2 ? -1 : 1) * width * (0.35 + random() * 1.8);
          p = inset({ x: q.x - direction.ty * side2, y: q.y + direction.tx * side2 }, face, box);
        } else if (options.technique === "axe") {
          p = startNearFracture(fractures, face, box, random) ?? flowStart(face, box, 0.05 + i % 3 * 0.19 + attempt * 0.025, (random() - 0.5) * 0.38);
        } else {
          const family = Math.floor(i / 2) % 2, member = i % 2;
          p = flowStart(
            face,
            box,
            0.025 + family * 0.17 + attempt * 0.016,
            (family ? -0.16 : 0.16) + (member ? -0.045 : 0.045) + (random() - 0.5) * 0.07
          );
        }
        if (!p) continue;
        if (!pointInPolygon(p, face.region) || !outsideReserves(p, face)) continue;
        const lean = options.technique === "axe" ? (random() - 0.5) * 0.34 : primary ? (Math.floor(i / 2) % 2 ? -0.13 : 0.13) + (random() - 0.5) * 0.13 : (random() - 0.5) * 0.72;
        points = trace(
          face,
          p,
          length,
          width,
          seed2 ^ hash9(key + "/" + attempt),
          options.technique,
          lean,
          options.technique === "jiesuo" && primary ? seed2 ^ hash9("curve-family/" + Math.floor(i / 2)) : seed2 ^ hash9(key)
        );
        if (available(points, width, face)) break;
        points = [];
      }
      if (!points.length) continue;
      strokes.push(source(key, points, width, inkTone, face, options.technique));
      if (primary) principal.push(points);
      if (options.technique === "jiesuo" && face.tone !== "light" && i % 5 === 2 && strokes.length < 22) {
        const branchSeed = seed2 ^ hash9(key + "/fork"), origin = points[Math.floor(points.length * 0.36)];
        const fork = trace(
          face,
          origin,
          length * (0.35 + random() * 0.3),
          width * 0.73,
          branchSeed,
          "jiesuo",
          (i % 2 ? -1 : 1) * (0.4 + random() * 0.37)
        );
        if (available(fork, width * 0.73, face)) strokes.push(source(
          key + "/fork",
          fork,
          width * 0.73,
          inkTone === "accent" ? "body" : "wash",
          face,
          "jiesuo"
        ));
      }
    }
    if (face.tone !== "light") for (const [index, fracture] of (face.fractures ?? []).entries()) {
      if (index >= options.detail || strokes.length >= 24) break;
      const random = createRandom(seed2 ^ hash9("crevice/" + fracture.id));
      const a = at2(fracture.points, 0.18 + random() * 0.3), b = at2(fracture.points, 0.58 + random() * 0.28);
      const dx = box.center.x - a.x, dy = box.center.y - a.y, magnitude = Math.hypot(dx, dy) || 1;
      const inset2 = box.scale * 0.016, width = box.scale * (0.011 + random() * 8e-3);
      const points = [
        { x: a.x + dx / magnitude * inset2, y: a.y + dy / magnitude * inset2, pressure: 0.28 },
        { x: (a.x + b.x) * 0.5 + dx / magnitude * inset2, y: (a.y + b.y) * 0.5 + dy / magnitude * inset2, pressure: 0.88 },
        { x: b.x + dx / magnitude * inset2, y: b.y + dy / magnitude * inset2, pressure: 0 }
      ];
      if (available(points, width, face)) strokes.push(source("crevice/" + fracture.id, points, width, "accent", face, options.technique));
    }
    if (strokes.length > 24) throw new RangeError("A rock face exceeded its texture budget");
    if (strokes.length) groups.push({ id: id2, role: "mark", strokes: ordinary(strokes, options, seed2) });
  }
  return groups;
}

// src/rock-form.ts
var sceneFields = ["width", "height", "seed", "background", "ink", "strokeWidth", "dryness", "opacity"];
var executionFields = [...sceneFields, "technique", "detail", "idPrefix"];
var formFields = ["position", "size", "pose", "seed"];
var inputFields = [.../* @__PURE__ */ new Set([...executionFields, ...formFields, "structure"])];
var GENERATOR7 = "ink-structured-rock-v1";
function fields7(value, allowed, name) {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new TypeError(`${name} must be an object`);
  for (const [key, item] of Object.entries(value)) if (!allowed.includes(key) || item === null) throw new RangeError(`Unsupported ${name} field: ${key}`);
}
function finite13(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new TypeError(`${name} must be finite`);
  return value;
}
function positive8(value, name) {
  if (finite13(value, name) <= 0) throw new RangeError(`${name} must be positive`);
  return value;
}
function text6(value) {
  if (typeof value !== "string" || !value.trim()) throw new TypeError("Rock identities must be nonempty strings");
  return value;
}
function unit4(value) {
  if (finite13(value, "pressure") < 0 || value > 1) throw new RangeError("Rock pressure must be in 0..1");
  return value;
}
function seed(value) {
  if (!Number.isSafeInteger(finite13(value, "seed"))) throw new RangeError("Rock seed must be a safe integer");
  return value >>> 0;
}
function hash10(value) {
  let key = 2166136261;
  for (const c of value) key = Math.imul(key ^ c.charCodeAt(0), 16777619);
  return key >>> 0;
}
function bounds(points) {
  const x = Math.min(...points.map((p) => p.x)), y = Math.min(...points.map((p) => p.y));
  const width = Math.max(...points.map((p) => p.x)) - x, height = Math.max(...points.map((p) => p.y)) - y;
  positive8(width, "rock span x");
  positive8(height, "rock span y");
  return { x, y, width, height, scale: Math.max(width, height) };
}
function polygon3(values) {
  if (!Array.isArray(values) || values.length < 3 || values.length > 128) throw new RangeError("Rock polygons need 3..128 vertices");
  const result = values.map((p) => {
    fields7(p, ["x", "y"], "rock vertex");
    return Object.freeze({ x: finite13(p.x, "x"), y: finite13(p.y, "y") });
  });
  const b = bounds(result);
  let twiceArea = 0;
  for (let i = 0; i < result.length; i++) {
    const a = result[i], p = result[(i + 1) % result.length];
    twiceArea += (a.x - b.x) * (p.y - b.y) - (p.x - b.x) * (a.y - b.y);
  }
  if (!Number.isFinite(twiceArea) || Math.abs(twiceArea) <= b.width * b.height * 1e-10) throw new RangeError("Rock polygons need finite nonzero area");
  return Object.freeze(result);
}
function path3(values) {
  if (!Array.isArray(values) || values.length < 2 || values.length > 512) throw new RangeError("Rock paths need 2..512 points");
  const copied = values.map((p) => {
    fields7(p, ["x", "y", "pressure"], "rock path point");
    return Object.freeze({ x: finite13(p.x, "x"), y: finite13(p.y, "y"), ...p.pressure === void 0 ? {} : { pressure: unit4(p.pressure) } });
  });
  let length = 0;
  for (let i = 1; i < copied.length; i++) length += Math.hypot(copied[i].x - copied[i - 1].x, copied[i].y - copied[i - 1].y);
  positive8(length, "rock path length");
  return Object.freeze(copied);
}
function lines(values, maximum) {
  if (!Array.isArray(values) || values.length > maximum) throw new RangeError(`Rock lines support at most ${maximum} entries`);
  const ids = /* @__PURE__ */ new Set();
  return Object.freeze(values.map((line) => {
    fields7(line, ["id", "points"], "rock line");
    text6(line.id);
    if (ids.has(line.id)) throw new RangeError("Duplicate rock line identity");
    ids.add(line.id);
    return Object.freeze({ id: line.id, points: path3(line.points) });
  }));
}
function contained(region, outline) {
  for (let i = 0; i < region.length; i++) {
    const a = region[i], b = region[(i + 1) % region.length];
    if (!pointInPolygon(a, outline)) throw new RangeError("Rock faces must stay inside their outline");
    const dx = b.x - a.x, dy = b.y - a.y, cuts = [0, 1];
    for (let j = 0; j < outline.length; j++) {
      const p = outline[j], q = outline[(j + 1) % outline.length], ex = q.x - p.x, ey = q.y - p.y;
      const den = dx * ey - dy * ex;
      if (Math.abs(den) < 1e-12 * Math.max(1, Math.hypot(dx, dy) * Math.hypot(ex, ey))) continue;
      const t = ((p.x - a.x) * ey - (p.y - a.y) * ex) / den, u = ((p.x - a.x) * dy - (p.y - a.y) * dx) / den;
      if (t > 0 && t < 1 && u >= 0 && u <= 1) cuts.push(t);
    }
    cuts.sort((x, y) => x - y);
    for (let j = 1; j < cuts.length; j++) {
      const t = (cuts[j - 1] + cuts[j]) * 0.5;
      if (!pointInPolygon({ x: a.x + dx * t, y: a.y + dy * t }, outline)) throw new RangeError("Rock face edges must stay inside their outline");
    }
  }
}
function ownStructure(value) {
  fields7(value, ["outline", "ridges", "faces"], "rock structure");
  const outline = polygon3(value.outline), ridges = lines(value.ridges, 32);
  if (!Array.isArray(value.faces) || !value.faces.length || value.faces.length > 8) throw new RangeError("Rock structures need 1..8 faces");
  const ids = /* @__PURE__ */ new Set();
  const faces = value.faces.map((face) => {
    fields7(face, ["id", "region", "flow", "tone", "fractures", "reserves"], "rock face");
    text6(face.id);
    if (ids.has(face.id)) throw new RangeError("Duplicate rock face identity");
    ids.add(face.id);
    if (!["light", "middle", "dark"].includes(face.tone)) throw new RangeError("Unknown rock face tone");
    const region = polygon3(face.region);
    contained(region, outline);
    if (face.reserves !== void 0 && (!Array.isArray(face.reserves) || face.reserves.length > 8)) throw new RangeError("Rock faces support at most 8 reserves");
    return Object.freeze({
      id: face.id,
      region,
      flow: path3(face.flow),
      tone: face.tone,
      ...face.fractures === void 0 ? {} : { fractures: lines(face.fractures, 8) },
      ...face.reserves === void 0 ? {} : { reserves: Object.freeze(face.reserves.map(polygon3)) }
    });
  });
  return Object.freeze({ outline, ridges, faces: Object.freeze(faces) });
}
function createRockForm(options = {}) {
  fields7(options, formFields, "rock form option");
  const pose = options.pose ?? "upright", size = positive8(options.size ?? 220, "size"), key = seed(options.seed ?? 1);
  if (!["upright", "reclining", "leaning"].includes(pose)) throw new RangeError("Unknown rock pose");
  const position = options.position ?? { x: 0, y: 0 };
  fields7(position, ["x", "y"], "position");
  finite13(position.x, "position.x");
  finite13(position.y, "position.y");
  const random = createRandom(key ^ 1638674927);
  const low = pose === "reclining", lean = pose === "leaning" ? 0.15 : 0;
  const vertices = low ? [[0.01, 0.96], [0.035, 0.71], [0.11, 0.53], [0.24, 0.49], [0.31, 0.24], [0.62, 0.065], [0.83, 0.12], [0.89, 0.43], [0.84, 0.58], [0.98, 0.66], [0.96, 0.92], [0.72, 1], [0.49, 0.99]] : pose === "leaning" ? [[0.05, 0.99], [0.13, 0.68], [0.18, 0.4], [0.32, 0.34], [0.31, 0.15], [0.59, 0.035], [0.8, 0.12], [0.88, 0.32], [0.79, 0.53], [0.88, 0.76], [0.8, 0.98], [0.57, 1.01], [0.36, 1.01]] : [[0.08, 1], [0.03, 0.76], [0.08, 0.51], [0.21, 0.37], [0.2, 0.14], [0.42, 0.035], [0.68, 0.15], [0.77, 0.39], [0.87, 0.54], [0.84, 0.72], [0.99, 0.9], [0.81, 1.02], [0.6, 1.02]];
  const width = size * (low ? 1 : pose === "leaning" ? 0.77 : 0.76), height = size * (low ? 0.57 : pose === "leaning" ? 0.89 : 1);
  const shift = (xy, amplitude = 0.022) => {
    const x = xy[0] + (random() - 0.5) * amplitude, y = xy[1] + (random() - 0.5) * amplitude;
    return { x: position.x + (x + lean * (1 - y)) * width, y: position.y + y * height };
  };
  const v = vertices.map((xy) => shift(xy));
  const z = shift(low ? [0.56, 0.42] : pose === "leaning" ? [0.63, 0.31] : [0.53, 0.32]);
  const m = shift(low ? [0.63, 0.63] : pose === "leaning" ? [0.49, 0.56] : [0.58, 0.57]);
  const n = shift(low ? [0.49, 0.78] : pose === "leaning" ? [0.53, 0.76] : [0.51, 0.73]);
  const p = (xy) => ({ ...shift(xy, 8e-3), pressure: 0.8 });
  const line = (id2, points) => ({ id: id2, points: points.map((q, i) => ({ ...q, pressure: i === points.length - 1 ? 0.08 : i === 0 ? 0.3 : 0.78 })) });
  const outline = v;
  const cap = [v[4], v[5], v[6], v[7], z];
  const front = [...v.slice(0, 5), z, m, n, v[12]];
  const side2 = [z, ...v.slice(7), n, m];
  const faces = [
    { id: "cap", region: cap, tone: "light", flow: [p(low ? [0.61, 0.14] : [0.48, 0.13]), p(low ? [0.63, 0.29] : [0.55, 0.23]), { ...z, pressure: 0.55 }], fractures: [] },
    {
      id: "front",
      region: front,
      tone: "light",
      flow: [
        p(low ? [0.35, 0.45] : pose === "leaning" ? [0.4, 0.35] : [0.3, 0.28]),
        p(low ? [0.31, 0.62] : pose === "leaning" ? [0.34, 0.56] : [0.36, 0.5]),
        p(low ? [0.24, 0.85] : pose === "leaning" ? [0.28, 0.78] : [0.26, 0.76]),
        p([0.27, 0.97])
      ],
      fractures: [line("upper-scar", [p(low ? [0.21, 0.55] : [0.19, 0.51]), p(low ? [0.27, 0.61] : [0.27, 0.58]), p(low ? [0.24, 0.71] : [0.24, 0.68])])]
    },
    {
      id: "side",
      region: side2,
      tone: "dark",
      flow: [
        p(low ? [0.69, 0.4] : pose === "leaning" ? [0.73, 0.37] : [0.68, 0.36]),
        p(low ? [0.79, 0.58] : pose === "leaning" ? [0.65, 0.55] : [0.7, 0.57]),
        p(low ? [0.78, 0.8] : pose === "leaning" ? [0.69, 0.75] : [0.73, 0.8]),
        p(pose === "leaning" ? [0.62, 0.97] : [0.77, 0.98])
      ],
      fractures: [
        line("near-fold", [{ ...z }, p(low ? [0.67, 0.58] : pose === "leaning" ? [0.57, 0.53] : [0.65, 0.52]), p(low ? [0.72, 0.69] : pose === "leaning" ? [0.63, 0.65] : [0.69, 0.65])]),
        line("foot-cleft", [p([0.84, 0.74]), p([0.76, 0.81]), p([0.79, 0.94])])
      ]
    }
  ];
  const mix4 = (a, b, t, pressure) => ({ x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t, pressure });
  const ridges = [
    { id: "upper-turn", points: [{ ...z, pressure: 0.28 }, { ...m, pressure: 0.78 }, mix4(m, n, 0.4, 0)] },
    { id: "foot-fold", points: [mix4(n, v[12], 0.25, 0.12), mix4(n, v[12], 0.61, 0.63), mix4(n, v[12], 0.84, 0)] },
    { id: "shoulder", points: [{ ...v[4], pressure: 0.08 }, mix4(v[4], z, 0.52, 0.63), { ...z, pressure: 0.34 }, mix4(z, v[7], 0.45, 0)] }
  ];
  return ownStructure({ outline, ridges, faces });
}
function execution(options) {
  fields7(options, executionFields, "rock document option");
  if (!["axe", "jiesuo"].includes(options.technique)) throw new RangeError("Structured rocks support axe or jiesuo");
  const detail = options.detail ?? 2;
  if (!Number.isInteger(detail) || detail < 1 || detail > 3) throw new RangeError("Rock detail must be an integer in 1..3");
  const idPrefix = text6(options.idPrefix ?? "rock");
  const selected = Object.fromEntries(sceneFields.filter((key) => key in options).map((key) => [key, options[key]]));
  const canonical = createStrokeGroupDocument([], selected).recipe.options;
  return Object.freeze({ ...canonical, seed: seed(canonical.seed ?? 1), technique: options.technique, detail, idPrefix });
}
function drawStructure(structure, options) {
  const prefix2 = `${options.idPrefix.length}:${options.idPrefix}`, ink = options.ink ?? "#252820", key = options.seed, extent = bounds(structure.outline);
  const scale = extent.scale, mark2 = (id2, points, width, opacity, dryness = 0.64, clip) => ({
    id: id2,
    points,
    options: { width, ink, opacity, dryness, axis: "center", gestureModel: "local-v1", smoothing: "linear", duration: 0, ...clip ? { clip } : {} }
  });
  const rough = (points, id2) => {
    const out = [];
    for (let i = 1; i < points.length; i++) {
      const a = points[i - 1], b = points[i], dx = b.x - a.x, dy = b.y - a.y, length = Math.hypot(dx, dy), steps = Math.min(32, Math.max(2, Math.ceil(length / 5)));
      for (let j = i === 1 ? 0 : 1; j <= steps; j++) {
        const t = j / steps, offset = getNoise1D(i * 7.3 + t * 3.7, key ^ hash10(id2)) * scale * 24e-4 * Math.sin(t * Math.PI);
        const at3 = (i - 1 + t) / (points.length - 1), gap = 0.34 + getNoise1D(3.71, key ^ hash10(id2)) * 0.06;
        const lift = id2.startsWith("contour") && (at3 > gap && at3 < gap + 0.045 || at3 > 0.81 && at3 < 0.85);
        out.push({
          x: a.x + dx * t - dy / (length || 1) * offset,
          y: a.y + dy * t + dx / (length || 1) * offset,
          pressure: lift ? 0 : (a.pressure ?? 0.65) * (1 - t) + (b.pressure ?? 0.65) * t
        });
      }
    }
    return out;
  };
  const v = structure.outline;
  const split2 = Math.max(2, Math.floor(v.length * 0.5));
  const contours = [v.slice(0, split2 + 1), v.slice(split2).concat([v[0]])].map((values, index) => mark2(
    "outline-" + index,
    rough(values.map((p, i) => ({ ...p, pressure: i === 0 ? 0.12 : i === values.length - 1 ? 0.05 : 0.55 + getNoise1D(i * 0.63 + 4.2, key ^ index) * 0.24 })), `contour-${index}`),
    options.strokeWidth ?? scale * 0.014,
    index ? 0.74 : 0.86
  ));
  const bones = structure.ridges.map((line) => mark2("ridge/" + line.id, rough(line.points, line.id), scale * 0.011, 0.7));
  const reserves = structure.faces.flatMap((face) => face.reserves ?? []);
  const safeBones = [...contours, ...bones].filter((stroke) => clearsRockReserves(stroke.points, stroke.options.width, reserves));
  const groups = safeBones.length ? [{ id: prefix2 + "/bones", role: "structure", strokes: safeBones }] : [];
  const parent = safeBones.length ? { parentId: prefix2 + "/bones" } : {};
  for (const face of structure.faces) {
    const id2 = prefix2 + `/face/${face.id.length}:${face.id}`, local = bounds(face.region);
    const wash = face.tone === "light" ? 9e-3 : face.tone === "dark" ? 0.045 : 0.025;
    const baseWidth = local.scale * 0.21, a = face.flow[0], b = face.flow[1], c = face.flow[Math.min(2, face.flow.length - 1)];
    const basePoints = [
      { x: a.x + (b.x - a.x) * 0.48, y: a.y + (b.y - a.y) * 0.48, pressure: 0.08 },
      { ...b, pressure: 0.6 },
      { x: b.x + (c.x - b.x) * 0.35, y: b.y + (c.y - b.y) * 0.35, pressure: 0 }
    ];
    if (clearsRockReserves(basePoints, baseWidth, face.reserves)) groups.push({ id: id2 + "/base", role: "mark", ...parent, strokes: [{
      id: "pale-slope",
      points: basePoints,
      options: { width: baseWidth, ink, opacity: wash, dryness: 0.24, axis: "side", smoothing: "catmull-rom", gestureModel: "local-v1", duration: 0, clip: face.region }
    }] });
    const fractures = (face.fractures ?? []).map((line) => mark2("cleft/" + line.id, rough(line.points, id2 + "/" + line.id), local.scale * (face.tone === "dark" ? 0.014 : 8e-3), face.tone === "dark" ? 0.82 : 0.46, 0.7, face.region)).filter((stroke) => clearsRockReserves(stroke.points, stroke.options.width, face.reserves));
    if (fractures.length) groups.push({ id: id2 + "/clefts", role: "mark", ...parent, strokes: fractures });
  }
  return groups;
}
function build(structure, options) {
  const owned = ownStructure(structure), canonical = execution(options), prefix2 = `${canonical.idPrefix.length}:${canonical.idPrefix}`;
  const base = drawStructure(owned, canonical), parent = base.some((group) => group.id === prefix2 + "/bones") ? { parentId: prefix2 + "/bones" } : {};
  const textures = generateRockTexture(owned, { technique: canonical.technique, detail: canonical.detail, seed: canonical.seed, idPrefix: canonical.idPrefix, ink: canonical.ink ?? "#252820" }).map((group) => ({ ...group, ...parent }));
  const groups = [...base, ...textures].map((group) => ({ ...group, strokes: group.strokes.map((stroke) => ({ ...stroke, options: {
    ...stroke.options,
    opacity: (stroke.options?.opacity ?? 1) * (canonical.opacity ?? 1),
    ...canonical.dryness === void 0 ? {} : { dryness: canonical.dryness }
  } })) }));
  const scene = Object.fromEntries(sceneFields.filter((key) => key in canonical).map((key) => [key, canonical[key]]));
  const document = createStrokeGroupDocument(groups, scene);
  const recipe = Object.freeze({ version: 1, generator: GENERATOR7, structure: owned, options: canonical });
  return Object.freeze({ version: 1, recipe, groups: document.recipe.groups, result: document.result });
}
function createRockDocument(input) {
  fields7(input, inputFields, "rock input");
  const options = Object.fromEntries(executionFields.filter((key) => key in input).map((key) => [key, input[key]]));
  const form = Object.fromEntries(formFields.filter((key) => key in input).map((key) => [key, input[key]]));
  if (input.structure !== void 0 && ["position", "size", "pose"].some((key) => key in input)) throw new RangeError("Supply either an authored rock structure or automatic layout controls");
  return build(input.structure ?? createRockForm(form), options);
}
function compileRockRecipe(recipe) {
  fields7(recipe, ["version", "generator", "structure", "options"], "rock recipe");
  if (recipe.version !== 1 || recipe.generator !== GENERATOR7) throw new RangeError("Unsupported structured rock recipe");
  return build(recipe.structure, recipe.options).result;
}
function reviseRockDocument(document, patch) {
  fields7(document, ["version", "recipe", "groups", "result"], "rock document");
  if (document.version !== 1) throw new RangeError("Unsupported rock document");
  fields7(patch, ["structure", "options"], "rock patch");
  compileRockRecipe(document.recipe);
  return build(patch.structure ?? document.recipe.structure, { ...document.recipe.options, ...patch.options });
}

// src/subject-macros.ts
var commonFields2 = ["id", "seed", "ink"];
var treeFields = [...commonFields2, "start", "angle", "size", "width", "depth", "style", "branches"];
var rockFields = [
  ...commonFields2,
  "position",
  "size",
  "outline",
  "region",
  "ridges",
  "textureCount",
  "moss",
  "mossCount",
  "mossAnchors",
  "flow",
  "construction",
  "technique",
  "pose",
  "detail",
  "structure"
];
var birdParts = ["tail", "back", "wing", "head", "beak", "feet", "eye"];
var birdFields = [...commonFields2, "position", "size", "angle", "type", "pose", "facing", "paper", "attachment", "parts"];
function fields8(value, allowed, name) {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new TypeError(`${name} must be an object`);
  for (const key of Object.keys(value)) if (!allowed.includes(key) || value[key] === null) throw new RangeError(`Unsupported ${name} field: ${key}`);
}
function finite14(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new TypeError(`${name} must be finite`);
  return value;
}
function positive9(value, name) {
  if (finite14(value, name) <= 0) throw new RangeError(`${name} must be positive`);
  return value;
}
function integer2(value, name, min, max) {
  if (!Number.isSafeInteger(finite14(value, name)) || value < min || value > max) throw new RangeError(`${name} must be an integer in ${min}..${max}`);
  return value;
}
function unit5(value, name) {
  if (finite14(value, name) < 0 || value > 1) throw new RangeError(`${name} must be in 0..1`);
  return value;
}
function text7(value) {
  if (typeof value !== "string" || !value.trim()) throw new TypeError("IDs must be nonempty strings");
  return value;
}
function colour4(value) {
  if (typeof value !== "string" || !/^#[0-9a-f]{6}$/i.test(value)) throw new RangeError("Macro colours must be #RRGGBB");
  return value.toLowerCase();
}
function point(value) {
  fields8(value, ["x", "y"], "point");
  return { x: finite14(value.x, "x"), y: finite14(value.y, "y") };
}
function path4(values) {
  if (!Array.isArray(values) || values.length < 2 || values.length > 4096) throw new RangeError("Macro paths need 2..4096 points");
  const owned = values.map((p) => {
    fields8(p, ["x", "y", "pressure"], "path point");
    return { x: finite14(p.x, "x"), y: finite14(p.y, "y"), ...p.pressure === void 0 ? {} : { pressure: unit5(p.pressure, "pressure") } };
  });
  if (!owned.some((p) => p.x !== owned[0].x || p.y !== owned[0].y)) throw new RangeError("Macro paths need nonzero length");
  return owned;
}
function polygon4(values) {
  if (!Array.isArray(values) || values.length < 3 || values.length > 4096) throw new RangeError("Macro regions need 3..4096 points");
  const owned = values.map(point), origin = owned[0];
  const area = owned.reduce((sum, a, i) => {
    const b = owned[(i + 1) % owned.length];
    return sum + (a.x - origin.x) * (b.y - origin.y) - (b.x - origin.x) * (a.y - origin.y);
  }, 0);
  if (!Number.isFinite(area) || Math.abs(area) < 1e-8) throw new RangeError("Macro regions need nonzero area");
  return owned;
}
function hash11(value) {
  let result = 2166136261;
  for (const ch of value) result = Math.imul(result ^ ch.charCodeAt(0), 16777619);
  return result >>> 0;
}
function settings(options, kind) {
  return {
    id: text7(options.id ?? kind),
    seed: integer2(options.seed ?? 1, "seed", -Number.MAX_SAFE_INTEGER, Number.MAX_SAFE_INTEGER) >>> 0,
    ink: colour4(options.ink ?? "#252b24")
  };
}
function mark(id2, points, width, options = {}) {
  return { id: id2, points, options: { width, opacity: 0.78, dryness: 0.5, smoothing: "catmull-rom", gestureModel: "local-v1", duration: 0, ...options } };
}
function finish(kind, groups, attachments, seed2) {
  if (groups.reduce((sum, g) => sum + g.strokes.length, 0) > 512) throw new RangeError("A subject macro cannot exceed 512 strokes");
  const document = createStrokeGroupDocument(groups, { width: 1, height: 1, seed: seed2 });
  const anchors = attachments.map((a) => {
    const p = point({ x: a.point.x, y: a.point.y }), t = point(a.tangent), length = Math.hypot(t.x, t.y);
    if (length <= 0) throw new RangeError("Attachment direction must be nonzero");
    return Object.freeze({ ...a, point: Object.freeze(p), tangent: Object.freeze({ x: t.x / length, y: t.y / length }) });
  });
  return Object.freeze({ version: 1, kind, groups: document.recipe.groups, attachments: Object.freeze(anchors) });
}
function station2(points, at3) {
  const lengths = points.slice(1).map((b, i) => Math.hypot(b.x - points[i].x, b.y - points[i].y));
  const total = lengths.reduce((a, b) => a + b, 0), distance3 = total * at3;
  let before = 0;
  for (let i = 0; i < lengths.length; i++) {
    const length = lengths[i];
    if (length > 0 && (before + length >= distance3 || i === lengths.length - 1)) {
      const a = points[i], b = points[i + 1], t = Math.max(0, Math.min(1, (distance3 - before) / length));
      return { point: { x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t, pressure: (a.pressure ?? 1) * (1 - t) + (b.pressure ?? 1) * t }, tangent: { x: (b.x - a.x) / length, y: (b.y - a.y) / length } };
    }
    before += length;
  }
  throw new RangeError("A branch needs finite nonzero length");
}
function branchStation(points, at3) {
  const result = station2(points, at3);
  if (!points.some((p) => p.x === result.point.x && p.y === result.point.y)) {
    let best = 0, error = Infinity;
    for (let i = 0; i < points.length - 1; i++) {
      const a = points[i], b = points[i + 1], length = Math.hypot(b.x - a.x, b.y - a.y);
      const distance3 = Math.abs(Math.hypot(result.point.x - a.x, result.point.y - a.y) + Math.hypot(b.x - result.point.x, b.y - result.point.y) - length);
      if (distance3 < error) {
        best = i;
        error = distance3;
      }
    }
    points.splice(best + 1, 0, result.point);
  }
  return result;
}
function createTreeMacro(options = {}) {
  fields8(options, treeFields, "tree option");
  const s = settings(options, "tree"), size = positive9(options.size ?? 160, "size"), width = positive9(options.width ?? size * 0.085, "width");
  const depth = integer2(options.depth ?? 3, "depth", 0, 6), start = point(options.start ?? { x: 0, y: 0 }), angle = finite14(options.angle ?? -Math.PI / 2, "angle");
  const style = options.style ?? "dry";
  if (!["dry", "wet"].includes(style)) throw new RangeError("Unknown tree style");
  const branches = [];
  if (options.branches !== void 0) {
    if (!Array.isArray(options.branches) || options.branches.length < 1 || options.branches.length > 127) throw new RangeError("Trees support 1..127 branches");
    const lookup = /* @__PURE__ */ new Map();
    for (const branch of options.branches) {
      fields8(branch, ["id", "points", "width", "parentId", "attachAt"], "branch");
      text7(branch.id);
      if (lookup.has(branch.id)) throw new RangeError("Duplicate branch ID");
      lookup.set(branch.id, branch);
    }
    const resolved = /* @__PURE__ */ new Map(), visiting = /* @__PURE__ */ new Set();
    const resolve = (id2) => {
      if (resolved.has(id2)) return resolved.get(id2);
      if (visiting.has(id2)) throw new RangeError("Branch parents must be acyclic");
      const source2 = lookup.get(id2);
      if (!source2) throw new RangeError("Unknown parent branch");
      visiting.add(id2);
      let points = path4(source2.points), parent;
      if (source2.parentId !== void 0) {
        parent = resolve(text7(source2.parentId));
        const at3 = unit5(source2.attachAt ?? 0.78, "attachAt"), anchor = branchStation(parent.points, at3).point;
        const dx = anchor.x - points[0].x, dy = anchor.y - points[0].y;
        points = points.map((p) => ({ ...p, x: p.x + dx, y: p.y + dy }));
      } else if (source2.attachAt !== void 0) throw new RangeError("attachAt requires parentId");
      const branchWidth = positive9(source2.width ?? (parent ? parent.width * 0.56 : width), "branch width");
      if (parent && branchWidth >= parent.width) throw new RangeError("Child branch width must be smaller than its parent");
      points = points.map((p, i) => ({ ...p, pressure: i === points.length - 1 ? 0 : p.pressure ?? 0.88 - i / points.length * 0.18 }));
      const branch = { id: id2, points, width: branchWidth, ...source2.parentId === void 0 ? {} : { parentId: source2.parentId, attachAt: source2.attachAt ?? 0.78 } };
      resolved.set(id2, branch);
      visiting.delete(id2);
      return branch;
    };
    for (const source2 of options.branches) resolve(source2.id);
    branches.push(...resolved.values());
  } else {
    const grow = (id2, p, a, length, w, level, parent, at3) => {
      const random = createRandom(s.seed ^ hash11(id2)), bend = (random() - 0.5) * 0.24;
      const points = [{ ...p, pressure: 0.9 }, ...[0.32, 0.7, 1].map((t, i) => ({ x: p.x + Math.cos(a + bend * t) * length * t, y: p.y + Math.sin(a + bend * t) * length * t, pressure: [0.96, 0.63, 0][i] }))];
      const branch = { id: id2, points, width: w, ...parent ? { parentId: parent.id, attachAt: at3 } : {} };
      branches.push(branch);
      if (level < depth) for (const [index, side2] of [-1, 1].entries()) {
        const at4 = 0.64 + random() * 0.18, anchor = branchStation(points, at4).point;
        grow(`${id2}.${index}`, anchor, a + side2 * (Math.PI / 12 + random() * Math.PI / 12), length * (0.57 + random() * 0.14), w * (0.48 + random() * 0.13), level + 1, branch, at4);
      }
    };
    grow("root", start, angle, size, width, 0);
  }
  const groups = [], attachments = [];
  for (const branch of branches) {
    const id2 = `${s.id.length}:${s.id}/branch/${branch.id}`, random = createRandom(s.seed ^ hash11(id2));
    const strokes = [mark("body", branch.points, branch.width, { ink: s.ink, opacity: style === "dry" ? 0.42 : 0.55, dryness: style === "dry" ? 0.5 : 0.22 })];
    const grain = jitterPath(branch.points.map((p, i) => ({ ...p, pressure: i === branch.points.length - 1 ? 0 : (p.pressure ?? 1) * (0.28 + random() * 0.37) })), branch.width * 0.05, { seed: s.seed ^ hash11(`${id2}/grain`), wavelength: Math.max(1, branch.width) });
    strokes.push(mark("grain", grain, branch.width * 0.38, { ink: s.ink, opacity: 0.7, dryness: 0.82, axis: "side" }));
    if (branch.parentId && random() > 0.42) {
      const p = branch.points[0], t = station2(branch.points, 0.1).tangent, reach = branch.width * 0.8;
      strokes.push(mark("joint", [{ x: p.x - t.x * reach * 0.2, y: p.y - t.y * reach * 0.2, pressure: 0.25 }, { ...p, pressure: 0.82 }, { x: p.x + t.x * reach, y: p.y + t.y * reach, pressure: 0 }], branch.width * 1.25, { ink: s.ink, opacity: 0.49, dryness: 0.15 }));
    }
    groups.push({ id: id2, role: "structure", ...branch.parentId ? { parentId: `${s.id.length}:${s.id}/branch/${branch.parentId}` } : {}, strokes });
    attachments.push(
      { id: `${branch.id}:root`, groupId: id2, point: branch.points[0], tangent: station2(branch.points, 0).tangent },
      { id: `${branch.id}:tip`, groupId: id2, point: branch.points.at(-1), tangent: station2(branch.points, 1).tangent }
    );
  }
  return finish("tree", groups, attachments, s.seed);
}
function createRockMacro(options = {}) {
  fields8(options, rockFields, "rock option");
  if (options.construction !== void 0) {
    if (options.construction !== "structured-v1") throw new RangeError("Unknown rock construction");
    if (["outline", "region", "ridges", "textureCount", "flow"].some((key) => key in options)) throw new RangeError("Structured rock overrides use structure with faces and flow guides");
    if (options.structure !== void 0 && ["position", "size", "pose"].some((key) => key in options)) throw new RangeError("Authored rock structure replaces automatic layout");
    const s2 = settings(options, "rock");
    const structured = createRockDocument({
      width: 1,
      height: 1,
      seed: s2.seed,
      ink: s2.ink,
      idPrefix: s2.id,
      technique: options.technique ?? "axe",
      ...options.detail === void 0 ? {} : { detail: options.detail },
      ...options.structure !== void 0 ? { structure: options.structure } : {
        ...options.position === void 0 ? {} : { position: options.position },
        ...options.size === void 0 ? {} : { size: options.size },
        ...options.pose === void 0 ? {} : { pose: options.pose }
      }
    });
    const decoration = createRockMacro({
      id: s2.id,
      seed: s2.seed,
      ink: s2.ink,
      outline: structured.recipe.structure.outline,
      ridges: [],
      textureCount: 0,
      ...options.moss === void 0 ? {} : { moss: options.moss },
      ...options.mossCount === void 0 ? {} : { mossCount: options.mossCount },
      ...options.mossAnchors === void 0 ? {} : { mossAnchors: options.mossAnchors }
    });
    const reserves = structured.recipe.structure.faces.flatMap((face) => face.reserves ?? []);
    const hasBones = structured.groups.some((group) => group.id === `${s2.id.length}:${s2.id}/bones`);
    const moss = decoration.groups.filter((group) => group.id.endsWith("/moss")).map((group) => {
      const { parentId, ...source2 } = group;
      return { ...source2, ...hasBones ? { parentId } : {}, strokes: group.strokes.filter((stroke) => clearsRockReserves(stroke.points, stroke.options?.width ?? 3, reserves)) };
    }).filter((group) => group.strokes.length);
    return finish("rock", [...structured.groups, ...moss], hasBones ? [...decoration.attachments] : [], s2.seed);
  }
  if (["technique", "pose", "detail", "structure"].some((key) => key in options)) throw new RangeError("Rock form controls require construction: structured-v1");
  const s = settings(options, "rock"), size = positive9(options.size ?? 100, "size"), position = point(options.position ?? { x: 0, y: 0 });
  const outline = polygon4(options.outline ?? [[0, 0.85], [0.08, 0.35], [0.34, 0.02], [0.67, 0.12], [0.88, 0.43], [1, 0.87], [0.71, 1], [0.2, 0.97]].map(([x, y]) => ({ x: position.x + x * size, y: position.y + y * size })));
  const region = polygon4(options.region ?? outline), xs = outline.map((p) => p.x), ys = outline.map((p) => p.y), left = Math.min(...xs), top = Math.min(...ys), w = Math.max(...xs) - left, h = Math.max(...ys) - top;
  const scale = Math.max(w, h), count = integer2(options.textureCount ?? 14, "textureCount", 0, 96), mossCount = integer2(options.mossCount ?? 8, "mossCount", 0, 32);
  if (options.moss !== void 0 && typeof options.moss !== "boolean") throw new TypeError("moss must be boolean");
  if (options.flow !== void 0 && typeof options.flow !== "function") throw new TypeError("flow must be a function");
  const ridges = options.ridges ?? [{ id: "fold", points: [{ x: left + w * 0.35, y: top + h * 0.07, pressure: 0.6 }, { x: left + w * 0.43, y: top + h * 0.43, pressure: 0.9 }, { x: left + w * 0.28, y: top + h * 0.8, pressure: 0.05 }] }];
  if (!Array.isArray(ridges) || ridges.length > 64) throw new RangeError("Rocks support at most 64 ridges");
  const boneStrokes = [mark("outline", [...outline.map((p, i) => ({ ...p, pressure: 0.32 + i % 3 * 0.23 })), { ...outline[0], pressure: 0 }], scale * 0.018, { ink: s.ink, dryness: 0.69, smoothing: "linear" })];
  const ridgeIds = /* @__PURE__ */ new Set();
  for (const ridge of ridges) {
    fields8(ridge, ["id", "points"], "ridge");
    text7(ridge.id);
    if (ridgeIds.has(ridge.id)) throw new RangeError("Duplicate ridge ID");
    ridgeIds.add(ridge.id);
    boneStrokes.push(mark(`ridge/${ridge.id}`, path4(ridge.points), scale * 0.016, { ink: s.ink, dryness: 0.61, smoothing: "linear" }));
  }
  const groups = [{ id: `${s.id.length}:${s.id}/bones`, role: "structure", strokes: boneStrokes }];
  groups.push({ id: `${s.id.length}:${s.id}/pale`, role: "mark", parentId: `${s.id.length}:${s.id}/bones`, strokes: [mark("shadow", [{ x: left + w * 0.57, y: top + h * 0.17, pressure: 0.25 }, { x: left + w * 0.68, y: top + h * 0.52, pressure: 0.9 }, { x: left + w * 0.62, y: top + h * 0.91, pressure: 0 }], scale * 0.32, { ink: s.ink, opacity: 0.12, dryness: 0.14, axis: "side", clip: region })] });
  const random = createRandom(s.seed ^ hash11(`${s.id.length}:${s.id}/texture`)), texture = [];
  for (let attempt = 0; texture.length < count && attempt < count * 60; attempt++) {
    const p = { x: left + random() * w, y: top + random() * h };
    if (!pointInPolygon(p, region)) continue;
    const direction = options.flow ? point(options.flow({ ...p })) : { x: 0.24 + (p.x - left) / Math.max(w, 1) * 0.24, y: 1 }, length = Math.hypot(direction.x, direction.y);
    if (length <= 0) throw new RangeError("Rock flow must be nonzero");
    const tx = direction.x / length, ty = direction.y / length, reach = scale * (0.09 + random() * 0.18), side2 = (random() - 0.5) * scale * 0.07;
    texture.push(mark(`facet/${texture.length}`, [{ ...p, pressure: 0.65 }, { x: p.x + tx * reach * 0.55 - ty * side2, y: p.y + ty * reach * 0.55 + tx * side2, pressure: 0.8 }, { x: p.x + tx * reach, y: p.y + ty * reach, pressure: 0 }], scale * (0.025 + random() * 0.035), { ink: s.ink, opacity: 0.3 + random() * 0.36, dryness: 0.61 + random() * 0.25, axis: "side", smoothing: "linear", clip: region }));
  }
  if (texture.length) groups.push({ id: `${s.id.length}:${s.id}/texture`, role: "mark", parentId: `${s.id.length}:${s.id}/bones`, strokes: texture });
  const anchors = options.mossAnchors?.map(point) ?? outline.filter((p) => p.y <= top + h * 0.35);
  if (options.mossAnchors !== void 0 && (!Array.isArray(options.mossAnchors) || anchors.length > 64)) throw new RangeError("Rocks support at most 64 moss anchors");
  if ((options.moss ?? true) && mossCount > 0 && anchors.length) {
    const mossRandom = createRandom(s.seed ^ hash11(`${s.id.length}:${s.id}/moss`)), moss = [];
    for (let i = 0; i < mossCount; i++) {
      const anchor = anchors[Math.floor(i / 3) % anchors.length], dx = (mossRandom() - 0.5) * scale * 0.11, dy = mossRandom() * scale * 0.045;
      const x = anchor.x + dx, y = anchor.y + dy, reach = scale * (0.02 + mossRandom() * 0.025);
      moss.push(mark(`dab/${i}`, [{ x, y, pressure: 0.24 }, { x: x + reach * 0.3, y: y + reach * 0.2, pressure: 0.94 }, { x: x + reach, y: y + reach * 0.35, pressure: 0 }], scale * (i % 3 === 0 ? 0.05 : 0.03), { ink: s.ink, opacity: i % 3 === 0 ? 0.95 : 0.7, dryness: 0.52, axis: "side" }));
    }
    groups.push({ id: `${s.id.length}:${s.id}/moss`, role: "mark", parentId: `${s.id.length}:${s.id}/bones`, strokes: moss });
  }
  return finish("rock", groups, anchors.map((p, i) => ({ id: `moss-anchor/${i}`, groupId: `${s.id.length}:${s.id}/bones`, point: p, tangent: { x: 1, y: 0 } })), s.seed);
}
function createBirdMacro(options = {}) {
  fields8(options, birdFields, "bird option");
  const s = settings(options, "bird"), size = positive9(options.size ?? 64, "size"), paper = colour4(options.paper ?? "#f5f2e9");
  if ((options.type ?? "crow") !== "crow") throw new RangeError("Only the crow study is available");
  const pose = options.pose ?? "sitting", facing = options.facing ?? "left";
  if (!["sitting", "looking-up", "looking-down"].includes(pose) || !["left", "right"].includes(facing)) throw new RangeError("Unknown bird pose or facing");
  let origin = point(options.position ?? { x: 0, y: 0 }), angle = finite14(options.angle ?? 0, "angle");
  if (options.attachment) {
    fields8(options.attachment, ["point", "tangent"], "attachment");
    origin = point(options.attachment.point);
    if (options.attachment.tangent) {
      const t = point(options.attachment.tangent);
      if (Math.hypot(t.x, t.y) <= 0) throw new RangeError("Perch direction must be nonzero");
      angle += Math.atan2(t.y, t.x);
    }
  }
  if (options.parts) fields8(options.parts, birdParts, "bird part");
  const flip = facing === "left" ? 1 : -1, c = Math.cos(angle), sn = Math.sin(angle);
  const transform = ([x, y, p = 1]) => ({ x: origin.x + (x * flip * c - y * sn) * size, y: origin.y + (x * flip * sn + y * c) * size, pressure: p });
  const draw = (id2, values, width, extra = {}) => mark(id2, values.map(transform), width * size, { ink: s.ink, ...extra });
  const h = pose === "looking-up" ? [-0.22, -0.64] : pose === "looking-down" ? [-0.39, -0.39] : [-0.31, -0.51], hx = h[0], hy = h[1];
  const beak = pose === "looking-up" ? [-0.12, -0.2] : pose === "looking-down" ? [-0.22, 0.16] : [-0.25, 0.045];
  const parts = { tail: [], back: [], wing: [], head: [], beak: [], feet: [], eye: [] };
  parts.tail.push(draw("main", [[0.21, -0.19, 0.48], [0.48, -0.01, 0.9], [0.9, 0.12, 0]], 0.095, { dryness: 0.76, opacity: 0.9 }), draw("split", [[0.23, -0.16, 0.3], [0.58, 0.12, 0.7], [0.84, 0.17, 0]], 0.045, { dryness: 0.84, opacity: 0.64 }));
  parts.back.push(draw("back-wash", [[hx * 0.6, hy * 0.8, 0.3], [-0.02, -0.4, 0.92], [0.22, -0.26, 0.7], [0.28, -0.13, 0]], 0.35, { opacity: 0.3, dryness: 0.16 }), draw("nape", [[hx, hy + 0.07, 0.3], [-0.13, -0.31, 0.8], [0.04, -0.31, 0]], 0.19, { opacity: 0.54, dryness: 0.25 }));
  const random = createRandom(s.seed ^ hash11(`${s.id.length}:${s.id}/wing`));
  for (let i = 0; i < 5; i++) {
    const x = -0.12 + i * 0.072, y = -0.29 + i * 0.035;
    parts.wing.push(draw(`feather/${i}`, [[x, y, 0.35], [x + 0.14, y + 0.07, 0.75 + random() * 0.2], [x + 0.26 + random() * 0.07, y + 0.15, 0]], 0.085 + random() * 0.035, { dryness: 0.58 + random() * 0.25, opacity: 0.57 + random() * 0.24 }));
  }
  parts.head.push(draw("head", [[hx + 0.09, hy - 0.04, 0.3], [hx, hy, 0.96], [hx - 0.065, hy + 0.075, 0.55]], 0.25, { dryness: 0.2, opacity: 0.91 }), draw("throat", [[hx - 0.02, hy + 0.06, 0.65], [hx + 0.06, hy + 0.16, 0.83], [hx + 0.15, hy + 0.2, 0]], 0.13, { dryness: 0.4, opacity: 0.65 }));
  parts.beak.push(draw("upper", [[hx - 0.06, hy + 0.035, 0.7], [hx + beak[0], hy + beak[1], 0]], 0.035, { dryness: 0.76, opacity: 1, smoothing: "linear" }), draw("lower", [[hx - 0.055, hy + 0.07, 0.65], [hx + beak[0] * 0.84, hy + beak[1] + 0.02, 0]], 0.019, { dryness: 0.66, opacity: 0.9, smoothing: "linear" }));
  parts.feet.push(draw("leg", [[-0.03, -0.09, 0.25], [0.01, -0.015, 0.85], [0, 0, 0.5]], 0.025, { dryness: 0.7, opacity: 0.9 }), draw("toe-left", [[0, 0, 0.75], [-0.09, 0.01, 0]], 0.024, { dryness: 0.66, opacity: 1 }), draw("toe-right", [[0, 0, 0.75], [0.12, 0.015, 0]], 0.022, { dryness: 0.71, opacity: 0.94 }));
  parts.eye.push(draw("socket", [[hx - 0.035, hy - 0.01, 0.2], [hx - 0.07, hy + 0.025, 0.7], [hx - 0.035, hy + 0.04, 0.35]], 0.065, { ink: paper, opacity: 0.95, dryness: 0.07 }), draw("pupil", [[hx - 0.055, hy + 8e-3, 0.95], [hx - 0.052, hy + 0.018, 0.85]], 0.031, { ink: s.ink, dryness: 0.59, opacity: 1 }));
  const groups = [];
  for (const part of birdParts) {
    const selected = options.parts?.[part] ?? parts[part];
    if (!Array.isArray(selected) || selected.length > 64) throw new RangeError("Each bird part supports at most 64 strokes");
    if (selected.length) groups.push({ id: `${s.id.length}:${s.id}/${part}`, role: part === "feet" ? "structure" : "mark", strokes: selected.map((stroke) => {
      fields8(stroke, ["id", "points", "options"], "bird stroke");
      return { id: stroke.id, points: path4(stroke.points), options: { ink: s.ink, ...stroke.options } };
    }) });
  }
  const feet = groups.find((g) => g.id === `${s.id.length}:${s.id}/feet`) ?? groups[0];
  return finish("bird", groups, feet ? [{ id: "perch", groupId: feet.id, point: origin, tangent: { x: c, y: sn } }] : [], s.seed);
}

// src/bark-document.ts
var GENERATOR8 = "ink-bark-groups-v1";
var branchFields = ["id", "points", "width", "leftEdge", "rightEdge", "shadowSide", "knots", "junctions"];
var knotFields = ["id", "at", "side", "offset", "size", "count", "kind"];
var documentFields = ["width", "height", "seed", "background", "ink", "strokeWidth", "dryness", "opacity"];
var optionFields3 = [...documentFields, "idPrefix", "contourWidth", "textureStrength"];
var clamp8 = (value) => Math.max(0, Math.min(1, value));
function fields9(value, allowed, name) {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new TypeError(`${name} must be an object`);
  for (const key of Object.keys(value)) if (!allowed.includes(key) || value[key] === null) throw new RangeError(`Unsupported ${name} field: ${key}`);
}
function finite15(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new TypeError(`${name} must be finite`);
  return value;
}
function range3(value, min, max, name) {
  if (finite15(value, name) < min || value > max) throw new RangeError(`${name} must be in ${min}..${max}`);
  return value;
}
function positive10(value, name) {
  if (finite15(value, name) <= 0) throw new RangeError(`${name} must be positive`);
  return value;
}
function identifier2(value) {
  if (typeof value !== "string" || !value.trim()) throw new TypeError("Bark IDs must be nonempty strings");
  return value;
}
function side(value) {
  if (value !== -1 && value !== 1) throw new RangeError("Bark side must be -1 or 1");
  return value;
}
function hash12(value) {
  let key = 2166136261;
  for (let i = 0; i < value.length; i++) key = Math.imul(key ^ value.charCodeAt(i), 16777619);
  return key >>> 0;
}
function ownedPath(values) {
  if (!Array.isArray(values) || values.length < 2 || values.length > 4096) throw new RangeError("Bark paths need 2..4096 points");
  const copied = values.map((point2) => {
    fields9(point2, ["x", "y", "pressure"], "bark point");
    return Object.freeze({
      x: finite15(point2.x, "x"),
      y: finite15(point2.y, "y"),
      ...point2.pressure === void 0 ? {} : { pressure: range3(point2.pressure, 0, 1, "pressure") }
    });
  });
  const samples = sampleStrokePath(copied, { spacing: Number.MAX_VALUE });
  if (samples.at(-1).distance <= 1e-8) throw new RangeError("Bark paths need nonzero length");
  return Object.freeze(copied);
}
function ownedWidth(value) {
  if (typeof value === "number") return positive10(value, "branch width");
  if (!Array.isArray(value) || value.length < 1 || value.length > 64) throw new RangeError("Bark width needs a number or 1..64 controls");
  let previous = -1;
  return Object.freeze(value.map((control) => {
    fields9(control, ["at", "width"], "bark width control");
    const at3 = range3(control.at, 0, 1, "width.at");
    if (at3 <= previous) throw new RangeError("Bark width controls must have increasing positions");
    previous = at3;
    return Object.freeze({ at: at3, width: positive10(control.width, "width.width") });
  }));
}
function ownedBranches(values) {
  if (!Array.isArray(values) || values.length < 1 || values.length > 16) throw new RangeError("Bark documents need 1..16 branches");
  const branchIds = /* @__PURE__ */ new Set();
  let knotCount = 0, strokeBudget = values.length * 2;
  return Object.freeze(values.map((branch) => {
    fields9(branch, branchFields, "bark branch");
    const id2 = identifier2(branch.id);
    if (branchIds.has(id2)) throw new RangeError("Duplicate bark branch ID");
    branchIds.add(id2);
    if (branch.shadowSide !== void 0) side(branch.shadowSide);
    const knots = branch.knots ?? [], junctions = branch.junctions ?? [];
    if (!Array.isArray(knots) || !Array.isArray(junctions) || junctions.length > 16) throw new RangeError("Bark knots and junctions must be bounded arrays");
    knotCount += knots.length;
    if (knotCount > 24) throw new RangeError("Bark documents support at most 24 knots");
    const knotIds = /* @__PURE__ */ new Set(), junctionIds = /* @__PURE__ */ new Set();
    const copiedKnots = knots.map((knot) => {
      fields9(knot, knotFields, "bark knot");
      const id3 = identifier2(knot.id);
      if (knotIds.has(id3)) throw new RangeError("Duplicate bark knot ID");
      knotIds.add(id3);
      range3(knot.at, 0, 1, "knot.at");
      if (knot.side !== void 0) side(knot.side);
      if (knot.offset !== void 0) range3(knot.offset, -1, 1, "knot.offset");
      if (knot.size !== void 0) range3(knot.size, 0.1, 2, "knot.size");
      const count = range3(knot.count ?? 8, 2, 20, "knot.count");
      if (!Number.isInteger(count)) throw new RangeError("Knot count must be an integer");
      if (knot.kind !== void 0 && !["knot", "cavity"].includes(knot.kind)) throw new RangeError("Unknown bark knot kind");
      strokeBudget += count + 3;
      if (strokeBudget > 512) throw new RangeError("Bark document exceeds the 512 stroke budget");
      return Object.freeze({ ...knot });
    });
    const copiedJunctions = junctions.map((junction) => {
      fields9(junction, ["id", "at", "side", "span"], "bark junction");
      const id3 = identifier2(junction.id);
      if (junctionIds.has(id3)) throw new RangeError("Duplicate bark junction ID");
      junctionIds.add(id3);
      return Object.freeze({ id: id3, at: range3(junction.at, 0, 1, "junction.at"), side: side(junction.side), span: range3(junction.span, 0, 1, "junction.span") });
    });
    return Object.freeze({
      id: id2,
      points: ownedPath(branch.points),
      width: ownedWidth(branch.width),
      ...branch.leftEdge === void 0 ? {} : { leftEdge: ownedPath(branch.leftEdge) },
      ...branch.rightEdge === void 0 ? {} : { rightEdge: ownedPath(branch.rightEdge) },
      ...branch.shadowSide === void 0 ? {} : { shadowSide: branch.shadowSide },
      ...branch.knots === void 0 ? {} : { knots: Object.freeze(copiedKnots) },
      ...branch.junctions === void 0 ? {} : { junctions: Object.freeze(copiedJunctions) }
    });
  }));
}
function widthAt(branch, at3) {
  if (typeof branch.width === "number") return branch.width;
  const controls = branch.width;
  for (let i = 1; i < controls.length; i++) {
    const left = controls[i - 1], right = controls[i];
    if (at3 <= right.at) {
      const t = clamp8((at3 - left.at) / (right.at - left.at));
      return left.width * (1 - t) + right.width * t;
    }
  }
  return controls.at(-1).width;
}
function stations(points) {
  const length = sampleStrokePath(points, { spacing: Number.MAX_VALUE }).at(-1).distance;
  return sampleStrokePath(points, { spacing: length / 128 });
}
function pointAt(samples, at3) {
  const distance3 = samples.at(-1).distance * at3;
  let index = Math.min(samples.length - 2, Math.floor(at3 * (samples.length - 1)));
  while (index > 0 && samples[index].distance > distance3) index--;
  while (index < samples.length - 2 && samples[index + 1].distance < distance3) index++;
  const left = samples[index], right = samples[index + 1];
  const t = (distance3 - left.distance) / (right.distance - left.distance);
  const nx = left.nx * (1 - t) + right.nx * t, ny = left.ny * (1 - t) + right.ny * t;
  const magnitude = Math.hypot(nx, ny) || 1;
  return {
    x: left.x * (1 - t) + right.x * t,
    y: left.y * (1 - t) + right.y * t,
    pressure: left.pressure * (1 - t) + right.pressure * t,
    distance: distance3,
    nx: nx / magnitude,
    ny: ny / magnitude
  };
}
function edgePressure(points) {
  const distances = [0];
  for (let i = 1; i < points.length; i++) distances.push(distances[i - 1] + Math.hypot(points[i].x - points[i - 1].x, points[i].y - points[i - 1].y));
  return (at3, fallback) => {
    const target = at3 * distances.at(-1);
    let low = 0, high = points.length - 1;
    while (high - low > 1) {
      const middle = Math.floor((low + high) / 2);
      if (distances[middle] <= target) low = middle;
      else high = middle;
    }
    const span = distances[high] - distances[low];
    const t = span ? (target - distances[low]) / span : 1;
    return (points[low].pressure ?? fallback) * (1 - t) + (points[high].pressure ?? fallback) * t;
  };
}
function createBarkDocument(branches, options) {
  fields9(options, optionFields3, "bark option");
  const { idPrefix = "bark", contourWidth = 0.06, textureStrength = 0.7, ...sceneOptions } = options;
  identifier2(idPrefix);
  range3(contourWidth, 5e-3, 0.3, "contourWidth");
  range3(textureStrength, 0, 1, "textureStrength");
  const checkedOptions = createStrokeGroupDocument([], sceneOptions).recipe.options;
  const canonical = Object.freeze({ ...checkedOptions, idPrefix, contourWidth, textureStrength });
  const owned = ownedBranches(branches), groups = [];
  const ink = canonical.ink ?? "#30382d", seed2 = canonical.seed ?? 1;
  function mark2(id2, points, width, style) {
    return { id: id2, points, options: {
      width,
      duration: 0,
      gestureModel: "local-v1",
      smoothing: "catmull-rom",
      ...style,
      opacity: (style.opacity ?? 1) * (canonical.opacity ?? 1),
      dryness: canonical.dryness ?? style.dryness ?? 0.5
    } };
  }
  for (const branch of owned) {
    const key = `${idPrefix.length}:${idPrefix}/${branch.id.length}:${branch.id}`;
    const contourId = key + "/contours", samples = stations(branch.points);
    const left = branch.leftEdge ? stations(branch.leftEdge) : void 0;
    const right = branch.rightEdge ? stations(branch.rightEdge) : void 0;
    const leftPressure = branch.leftEdge ? edgePressure(branch.leftEdge) : void 0;
    const rightPressure = branch.rightEdge ? edgePressure(branch.rightEdge) : void 0;
    const widthPositions = typeof branch.width === "number" ? [] : branch.width.map((control) => control.at);
    const edgePositions = [.../* @__PURE__ */ new Set([...samples.map((_, i) => i / (samples.length - 1)), ...widthPositions])].sort((a, b) => a - b);
    const maxWidth = typeof branch.width === "number" ? branch.width : Math.max(...branch.width.map((control) => control.width));
    const edgeAt = (at3, direction) => {
      const authored = direction === -1 ? left : right;
      if (authored) {
        const point2 = pointAt(authored, at3);
        return { x: point2.x, y: point2.y };
      }
      const p = pointAt(samples, at3), radius = widthAt(branch, at3) * 0.5 * direction;
      return { x: p.x + p.nx * radius, y: p.y + p.ny * radius };
    };
    const clip = [...edgePositions.map((at3) => edgeAt(at3, -1)), ...edgePositions.slice().reverse().map((at3) => edgeAt(at3, 1))];
    const contours = [];
    for (const direction of [-1, 1]) {
      const random = createRandom(seed2 ^ hash12(key + "/edge/" + direction));
      const noise6 = createNoise1D(seed2 ^ hash12(key + "/edge-pressure/" + direction));
      const gaps = (branch.junctions ?? []).filter((j) => j.side === direction && j.span > 0).map((j) => ({ start: Math.max(0, j.at - j.span / 2), end: Math.min(1, j.at + j.span / 2) }));
      for (let i = 0; i < 3; i++) {
        const start = 0.08 + random() * 0.8;
        gaps.push({ start, end: Math.min(1, start + 0.012 + random() * 0.024) });
      }
      const positions = [
        ...edgePositions,
        ...gaps.flatMap((g) => [g.start, (g.start + g.end) / 2, g.end])
      ].sort((a, b) => a - b);
      const points = [...new Set(positions)].map((at3) => {
        const p = pointAt(samples, at3), edge = edgeAt(at3, direction);
        const authoredPressure = direction === -1 ? leftPressure : rightPressure;
        const load = authoredPressure?.(at3, p.pressure) ?? p.pressure;
        const shift = branch.leftEdge || branch.rightEdge ? 0 : noise6(at3 * 23 + 4) * widthAt(branch, at3) * 0.012;
        const pressure = gaps.some((g) => at3 >= g.start && at3 <= g.end) ? 0 : clamp8((0.7 + noise6(at3 * 15 + 1) * 0.23) * load * widthAt(branch, at3) / maxWidth);
        return { x: edge.x + p.nx * shift, y: edge.y + p.ny * shift, pressure };
      });
      contours.push(mark2(
        direction === -1 ? "minus-edge" : "plus-edge",
        points,
        canonical.strokeWidth ?? maxWidth * contourWidth,
        { ink, axis: "center", opacity: direction === (branch.shadowSide ?? 1) ? 0.83 : 0.53, dryness: 0.47 }
      ));
    }
    groups.push({ id: contourId, role: "structure", strokes: contours });
    for (const knot of branch.knots ?? []) {
      const id2 = key + `/knot/${knot.id.length}:${knot.id}`, random = createRandom(seed2 ^ hash12(id2));
      const p = pointAt(samples, knot.at), width = widthAt(branch, knot.at), size = width * (knot.size ?? 0.65);
      const direction = knot.side ?? branch.shadowSide ?? 1;
      const offset = (knot.offset ?? direction * 0.35) * width * 0.5;
      const origin = { x: p.x + p.nx * offset, y: p.y + p.ny * offset };
      const local = (along, across, pressure) => ({
        x: origin.x + p.ny * along + p.nx * across,
        y: origin.y - p.nx * along + p.ny * across,
        pressure
      });
      const marks = [];
      const cavity = knot.kind === "cavity";
      for (let i = 0; i < (knot.count ?? 8); i++) {
        const primary = i % 4 === 0;
        let along = (random() + random() - 1) * size * 0.65;
        let across = (random() + random() - 1) * size * 0.24;
        if (cavity) {
          const angle = random() * Math.PI * 1.5 + Math.PI * 0.25;
          along = Math.cos(angle) * size * (0.36 + random() * 0.1);
          across = Math.sin(angle) * size * (0.23 + random() * 0.09) * direction;
          if (primary) {
            along = size * (0.2 + random() * 0.2);
            across = direction * size * (0.18 + random() * 0.12);
          }
        } else if (i === 0) {
          along = (random() - 0.5) * size * 0.08;
          across = (random() - 0.5) * size * 0.08;
        }
        const reach = size * (0.09 + random() * 0.15) * (cavity && along < 0 ? -1 : 1);
        const bend = size * (random() - 0.5) * 0.1;
        const points = [
          local(along, across, 0.18),
          local(along + reach * 0.3, across + bend, primary ? 0.94 : 0.63),
          local(along + reach * 0.7, across + bend * 0.7, 0.5),
          local(along + reach, across, 0)
        ];
        const contact = size * (cavity ? primary ? 0.1 + random() * 0.08 : 0.045 + random() * 0.045 : primary ? 0.18 + random() * 0.11 : 0.075 + random() * 0.075);
        marks.push(mark2("dab-" + i, points, contact, {
          ink,
          axis: "center",
          clip,
          opacity: textureStrength * (primary ? 0.85 : 0.35 + random() * 0.3),
          dryness: 0.4 + random() * 0.28
        }));
      }
      const rim = cavity ? [local(-size * 0.4, 0, 0.1), local(-size * 0.2, direction * size * 0.23, 0.8), local(size * 0.14, direction * size * 0.26, 0.6), local(size * 0.36, direction * size * 0.08, 0)] : [local(-size * 0.32, -size * 0.08, 0.2), local(-size * 0.1, direction * size * 0.15, 0.83), local(size * 0.25, direction * size * 0.1, 0)];
      marks.push(mark2(
        "crack",
        rim,
        cavity ? Math.min(width * 0.045, size * 0.08) : width * 0.045,
        { ink, axis: "center", opacity: 0.8 * textureStrength, dryness: 0.5, clip }
      ));
      for (let i = 0; i < 2; i++) {
        const along = (i ? 1 : -1) * size * (0.3 + random() * 0.15);
        const across = direction * size * ((cavity ? 0.32 : 0.14) + random() * 0.08);
        const contact = width * (0.05 + random() * 0.035);
        marks.push(mark2(
          "scuff-" + i,
          [
            local(along, across, 0.12),
            local(along + size * 0.16, across * 0.9, 0.7),
            local(along + size * 0.36, across * 0.65, 0)
          ],
          cavity ? Math.min(contact, size * 0.12) : contact,
          { ink, axis: "side", opacity: textureStrength * 0.28, dryness: 0.72, clip }
        ));
      }
      groups.push({ id: id2, role: "mark", parentId: contourId, strokes: marks });
    }
  }
  const document = createStrokeGroupDocument(groups, checkedOptions);
  const recipe = Object.freeze({ version: 1, generator: GENERATOR8, branches: owned, options: canonical });
  return Object.freeze({ version: 1, recipe, groups: document.recipe.groups, result: document.result });
}
function assertRecipe7(recipe) {
  fields9(recipe, ["version", "generator", "branches", "options"], "bark recipe");
  if (recipe.version !== 1 || recipe.generator !== GENERATOR8) throw new RangeError("Unsupported bark recipe version or generator");
}
function compileBarkRecipe(recipe) {
  assertRecipe7(recipe);
  return createBarkDocument(recipe.branches, recipe.options).result;
}
function reviseBarkDocument(document, patch) {
  fields9(document, ["version", "recipe", "groups", "result"], "bark document");
  if (document.version !== 1) throw new RangeError("Unsupported bark document version");
  assertRecipe7(document.recipe);
  const original = createBarkDocument(document.recipe.branches, document.recipe.options);
  fields9(patch, ["branches", "options"], "bark patch");
  return createBarkDocument(patch.branches ?? original.recipe.branches, { ...original.recipe.options, ...patch.options });
}

// src/vegetation-document.ts
var GENERATOR9 = "ink-vegetation-guides-v1";
var programFields3 = /* @__PURE__ */ new Set(["technique", "width", "height", "seed", "background", "ink", "strokeWidth", "dryness", "opacity", "strength"]);
var unitFields = /* @__PURE__ */ new Set(["id", "role", "strokes"]);
var strokeFields4 = /* @__PURE__ */ new Set(["id", "points", "options"]);
var strokeOptionFields3 = /* @__PURE__ */ new Set([
  "width",
  "opacity",
  "dryness",
  "smoothing",
  "clip",
  "start",
  "duration",
  "axis",
  "entry",
  "finish",
  "pressureProfile",
  "turn",
  "rhythm",
  "drag",
  "strength",
  "controls"
]);
var pointFields3 = /* @__PURE__ */ new Set(["x", "y", "pressure"]);
var clipFields2 = /* @__PURE__ */ new Set(["x", "y"]);
var controlFields3 = /* @__PURE__ */ new Set(["at", "pressure", "side", "angle", "dryness", "inkLoad"]);
var defaults2 = {
  moss: { width: 9, dryness: 0.5, opacity: 0.78 },
  "dot-leaf": { width: 15, dryness: 0.35, opacity: 0.78 },
  "outline-leaf": { width: 2.2, dryness: 0.32, opacity: 0.74 }
};
function fields10(value, allowed, name) {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new TypeError(`${name} must be an object`);
  for (const key of Object.keys(value)) {
    if (!allowed.has(key)) throw new RangeError(`Unsupported ${name} field: ${key}`);
    if (value[key] === null) throw new TypeError(`${name}.${key} cannot be null`);
  }
}
function finite16(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new TypeError(`${name} must be finite`);
  return value;
}
function positive11(value, name) {
  if (finite16(value, name) <= 0) throw new RangeError(`${name} must be positive`);
  return value;
}
function unit6(value, name) {
  if (finite16(value, name) < 0 || value > 1) throw new RangeError(`${name} must be in 0..1`);
  return value;
}
function text8(value, name) {
  if (typeof value !== "string" || !value.trim()) throw new TypeError(`${name} must be a nonempty string`);
}
function colour5(value, name) {
  if (typeof value !== "string" || !/^#[0-9a-f]{6}$/i.test(value)) throw new RangeError(`${name} must be a #RRGGBB colour`);
  return value.toLowerCase();
}
function hashText4(value) {
  let hash13 = 2166136261;
  for (let i = 0; i < value.length; i++) hash13 = Math.imul(hash13 ^ value.charCodeAt(i), 16777619);
  return hash13 >>> 0;
}
function validateProgram2(options) {
  fields10(options, programFields3, "vegetation option");
  if (!["moss", "dot-leaf", "outline-leaf"].includes(options.technique)) throw new RangeError("Unsupported vegetation technique");
  positive11(options.width, "width");
  positive11(options.height, "height");
  if (options.seed !== void 0 && !Number.isSafeInteger(finite16(options.seed, "seed"))) throw new RangeError("seed must be a safe integer");
  for (const key of ["background", "ink"]) if (options[key] !== void 0) colour5(options[key], key);
  if (options.strokeWidth !== void 0) positive11(options.strokeWidth, "strokeWidth");
  for (const key of ["dryness", "opacity", "strength"]) if (options[key] !== void 0) unit6(options[key], key);
}
function validateStroke(source2) {
  fields10(source2, strokeFields4, "vegetation stroke");
  text8(source2.id, "stroke.id");
  if (!Array.isArray(source2.points) || source2.points.length < 2 || source2.points.length > 4096) throw new RangeError("A vegetation path supports 2..4096 points");
  for (const point2 of source2.points) {
    fields10(point2, pointFields3, "vegetation point");
    finite16(point2.x, "point.x");
    finite16(point2.y, "point.y");
    if (point2.pressure !== void 0) unit6(point2.pressure, "point.pressure");
  }
  if (source2.options === void 0) return;
  fields10(source2.options, strokeOptionFields3, "vegetation stroke option");
  if (source2.options.clip !== void 0) {
    if (!Array.isArray(source2.options.clip) || source2.options.clip.length > 4096) throw new RangeError("vegetation stroke clip supports at most 4096 points");
    for (const point2 of source2.options.clip) fields10(point2, clipFields2, "vegetation clip point");
  }
  if (source2.options.controls !== void 0) {
    if (!Array.isArray(source2.options.controls)) throw new TypeError("vegetation controls must be an array");
    for (const control of source2.options.controls) fields10(control, controlFields3, "vegetation control");
  }
}
function createSplitVegetationUnit(id2, source2, bundles) {
  text8(id2, "vegetation unit id");
  validateStroke(source2);
  if (!Array.isArray(bundles) || bundles.length < 2 || bundles.length > 32) throw new RangeError("Split contact supports 2..32 bundles");
  const ids = /* @__PURE__ */ new Set();
  for (const bundle of bundles) {
    fields10(bundle, /* @__PURE__ */ new Set(["id", "offset", "width", "pressureScale"]), "vegetation contact bundle");
    text8(bundle.id, "bundle.id");
    if (ids.has(bundle.id)) throw new RangeError(`Duplicate contact bundle id: ${bundle.id}`);
    ids.add(bundle.id);
    finite16(bundle.offset, "bundle.offset");
    positive11(bundle.width, "bundle.width");
    if (bundle.pressureScale !== void 0) unit6(bundle.pressureScale, "bundle.pressureScale");
  }
  const original = createBrushDocument(source2.points, source2.options ?? {});
  const points = original.recipe.points;
  const sparse = Object.fromEntries(Object.keys(source2.options ?? {}).filter((key) => source2.options[key] !== void 0).map((key) => [key, original.recipe.options[key]]));
  const before = [], after = [];
  let previous = -1, next = -1;
  for (let i = 0; i < points.length; i++) {
    if (i > 0 && (points[i].x !== points[i - 1].x || points[i].y !== points[i - 1].y)) previous = i - 1;
    before[i] = previous;
  }
  for (let i = points.length - 1; i >= 0; i--) {
    if (i < points.length - 1 && (points[i].x !== points[i + 1].x || points[i].y !== points[i + 1].y)) next = i + 1;
    after[i] = next;
  }
  const direction = (a, b) => {
    const x = finite16(b.x - a.x, "contact tangent.x"), y = finite16(b.y - a.y, "contact tangent.y");
    const length = Math.hypot(x, y);
    if (!Number.isFinite(length) || length === 0) throw new RangeError("Contact tangent must have finite, nonzero length");
    return { x: x / length, y: y / length };
  };
  const normals = points.map((point2, i) => {
    const incoming = before[i] < 0 ? void 0 : direction(points[before[i]], point2);
    const outgoing = after[i] < 0 ? void 0 : direction(point2, points[after[i]]);
    const fallback = outgoing ?? incoming;
    const x = (incoming?.x ?? 0) + (outgoing?.x ?? 0), y = (incoming?.y ?? 0) + (outgoing?.y ?? 0);
    const length = Math.hypot(x, y);
    const tangent3 = length > 1e-12 ? { x: x / length, y: y / length } : fallback;
    return { x: -tangent3.y, y: tangent3.x };
  });
  const strokes = bundles.map((bundle) => {
    const pressureScale = bundle.pressureScale ?? 1;
    const shifted = points.map((point2, i) => ({
      ...point2,
      ...bundle.offset === 0 ? {} : {
        x: finite16(point2.x + normals[i].x * bundle.offset, "contact point.x"),
        y: finite16(point2.y + normals[i].y * bundle.offset, "contact point.y")
      },
      ...pressureScale === 1 ? {} : { pressure: (point2.pressure ?? 1) * pressureScale }
    }));
    const member = createBrushDocument(shifted, { ...sparse, width: bundle.width });
    return Object.freeze({
      id: `${source2.id.length}:${source2.id}/${bundle.id.length}:${bundle.id}`,
      points: member.recipe.points,
      options: Object.freeze({ ...sparse, width: bundle.width })
    });
  });
  return Object.freeze({ id: id2, strokes: Object.freeze(strokes) });
}
function contactPreset2(technique, structure) {
  if (structure) return {
    axis: "center",
    smoothing: "catmull-rom",
    entry: "preserve",
    finish: "preserve",
    turn: "preserve",
    controls: [{ at: 0, pressure: 1, side: 0, angle: 1.5 }, { at: 1, pressure: 1, side: 0, angle: 1.5 }]
  };
  if (technique === "moss") return {
    axis: "center",
    smoothing: "catmull-rom",
    entry: "preserve",
    finish: "open",
    turn: "preserve",
    controls: [
      { at: 0, pressure: 0.28, side: 0.08, angle: 1.5 },
      { at: 0.3, pressure: 0.9, side: 0.26, angle: 1.3 },
      { at: 0.62, pressure: 0.76, side: 0.34, angle: 1.65 },
      { at: 1, pressure: 0.12, side: 0.08, angle: 1.5 }
    ]
  };
  if (technique === "dot-leaf") return {
    axis: "side",
    smoothing: "catmull-rom",
    entry: "preserve",
    finish: "open",
    turn: "preserve",
    controls: [
      { at: 0, pressure: 0.16, side: 0.18, angle: 1.4 },
      { at: 0.3, pressure: 1, side: 0.76, angle: 1.35 },
      { at: 0.62, pressure: 0.68, side: 0.55, angle: 1.6 },
      { at: 1, pressure: 0.03, side: 0.08, angle: 1.5 }
    ]
  };
  return {
    // Both boundaries are supplied explicitly; neither filling nor white erasure occurs.
    axis: "center",
    smoothing: "catmull-rom",
    entry: "preserve",
    finish: "preserve",
    turn: "preserve",
    controls: [
      { at: 0, pressure: 0.65, side: 0.02, angle: 1.5 },
      { at: 0.38, pressure: 0.95, side: 0.06, angle: 1.4 },
      { at: 1, pressure: 0.35, side: 0.02, angle: 1.5 }
    ]
  };
}
function createVegetationDocument(units, options) {
  validateProgram2(options);
  if (!Array.isArray(units) || units.length > 512) throw new RangeError("Vegetation documents support at most 512 units");
  const unitIds = /* @__PURE__ */ new Set();
  let strokeCount = 0;
  for (const source2 of units) {
    fields10(source2, unitFields, "vegetation unit");
    text8(source2.id, "unit.id");
    if (unitIds.has(source2.id)) throw new RangeError(`Duplicate vegetation unit id: ${source2.id}`);
    unitIds.add(source2.id);
    if (source2.role !== void 0 && !["structure", "mark"].includes(source2.role)) throw new RangeError("Unsupported vegetation unit role");
    if (!Array.isArray(source2.strokes) || source2.strokes.length < 1 || source2.strokes.length > 512) throw new RangeError("A vegetation unit supports 1..512 strokes");
    strokeCount += source2.strokes.length;
    if (strokeCount > 512) throw new RangeError("Vegetation documents support at most 512 source strokes");
    const ids = /* @__PURE__ */ new Set();
    for (const stroke of source2.strokes) {
      validateStroke(stroke);
      if (ids.has(stroke.id)) throw new RangeError(`Duplicate stroke id in unit ${source2.id}: ${stroke.id}`);
      ids.add(stroke.id);
    }
  }
  const builder = createInkScene({
    width: options.width,
    height: options.height,
    seed: options.seed ?? 1,
    background: colour5(options.background ?? "#f5f2e9", "background")
  });
  const scene = builder.snapshot(), authored = [];
  for (const source2 of units) {
    const structure = source2.role === "structure", preset = structure ? { width: 2.4, dryness: 0.5, opacity: 0.65 } : defaults2[options.technique];
    const strokes = [];
    for (const stroke of source2.strokes) {
      const id2 = `${source2.id.length}:${source2.id}/${stroke.id.length}:${stroke.id}`;
      const overrides = Object.fromEntries(Object.entries(stroke.options ?? {}).filter(([, value]) => value !== void 0));
      const brush = createBrushDocument(stroke.points, {
        ...contactPreset2(options.technique, structure),
        width: options.strokeWidth ?? preset.width,
        dryness: options.dryness ?? preset.dryness,
        opacity: options.opacity ?? preset.opacity,
        strength: options.strength ?? 1,
        ...overrides,
        id: id2,
        seed: (scene.seed ^ hashText4(id2)) >>> 0,
        ink: colour5(options.ink ?? "#20251f", "ink"),
        gestureModel: "local-v1"
      });
      const sparse = {};
      for (const key of Object.keys(stroke.options ?? {})) {
        if (stroke.options[key] !== void 0) sparse[key] = brush.recipe.options[key];
      }
      strokes.push(Object.freeze({
        id: stroke.id,
        points: brush.recipe.points,
        ...stroke.options === void 0 ? {} : { options: Object.freeze(sparse) }
      }));
      builder.stroke(brush.result.points, brush.result);
    }
    authored.push(Object.freeze({ id: source2.id, ...source2.role === void 0 ? {} : { role: source2.role }, strokes: Object.freeze(strokes) }));
  }
  const sparseOptions = Object.fromEntries(Object.entries(options).filter(([, value]) => value !== void 0).map(([key, value]) => [key, key === "ink" || key === "background" ? colour5(value, key) : value]));
  const recipe = Object.freeze({
    version: 1,
    generator: GENERATOR9,
    units: Object.freeze(authored),
    options: Object.freeze(sparseOptions)
  });
  return Object.freeze({ version: 1, recipe, result: builder.snapshot() });
}
function assertRecipe8(recipe) {
  if (!recipe || recipe.version !== 1) throw new RangeError("Unsupported vegetation recipe version");
  fields10(recipe, /* @__PURE__ */ new Set(["version", "generator", "units", "options"]), "vegetation recipe");
  if (recipe.generator !== GENERATOR9) throw new RangeError("Unsupported vegetation generator");
}
function compileVegetationRecipe(recipe) {
  assertRecipe8(recipe);
  return createVegetationDocument(recipe.units, recipe.options).result;
}
function reviseVegetationDocument(document, patch) {
  if (!document || document.version !== 1) throw new RangeError("Unsupported vegetation document version");
  fields10(document, /* @__PURE__ */ new Set(["version", "recipe", "result"]), "vegetation document");
  assertRecipe8(document.recipe);
  fields10(patch, /* @__PURE__ */ new Set(["units", "options"]), "vegetation patch");
  if (patch.options !== void 0) fields10(patch.options, programFields3, "vegetation option");
  return createVegetationDocument(
    patch.units === void 0 ? document.recipe.units : patch.units,
    { ...document.recipe.options, ...patch.options }
  );
}
function transformVegetationUnit(document, unitId, transform) {
  if (!document || document.version !== 1) throw new RangeError("Unsupported vegetation document version");
  fields10(document, /* @__PURE__ */ new Set(["version", "recipe", "result"]), "vegetation document");
  assertRecipe8(document.recipe);
  validateProgram2(document.recipe.options);
  text8(unitId, "vegetation unit id");
  fields10(transform, /* @__PURE__ */ new Set(["translation", "rotation", "pivot", "widthScale"]), "vegetation transform");
  const rotation = transform.rotation === void 0 ? 0 : finite16(transform.rotation, "rotation");
  const widthScale = transform.widthScale === void 0 ? 1 : positive11(transform.widthScale, "widthScale");
  const vector = (value, name) => {
    fields10(value, clipFields2, name);
    return { x: finite16(value.x, `${name}.x`), y: finite16(value.y, `${name}.y`) };
  };
  const translation = transform.translation === void 0 ? { x: 0, y: 0 } : vector(transform.translation, "translation");
  const pivot = transform.pivot === void 0 ? { x: 0, y: 0 } : vector(transform.pivot, "pivot");
  if (rotation !== 0 && transform.pivot === void 0) throw new RangeError("A nonzero rotation requires an explicit pivot");
  const units = document.recipe.units;
  if (!Array.isArray(units) || units.length > 512) throw new RangeError("Vegetation documents support at most 512 units");
  const selected = units.find((source2) => source2?.id === unitId);
  if (!selected) throw new RangeError(`Unknown vegetation unit id: ${unitId}`);
  fields10(selected, unitFields, "vegetation unit");
  if (!Array.isArray(selected.strokes) || selected.strokes.length < 1 || selected.strokes.length > 512) throw new RangeError("A vegetation unit supports 1..512 strokes");
  const geometryChanged = rotation !== 0 || translation.x !== 0 || translation.y !== 0;
  if (!geometryChanged && widthScale === 1) return reviseVegetationDocument(document, {});
  const cosine = Math.cos(rotation), sine = Math.sin(rotation);
  const move = (point2) => {
    const x = finite16(point2.x, "transform point.x"), y = finite16(point2.y, "transform point.y");
    const dx = x - pivot.x, dy = y - pivot.y;
    return {
      ...point2,
      x: finite16((rotation === 0 ? x : pivot.x + dx * cosine - dy * sine) + translation.x, "transformed point.x"),
      y: finite16((rotation === 0 ? y : pivot.y + dx * sine + dy * cosine) + translation.y, "transformed point.y")
    };
  };
  const strokes = selected.strokes.map((stroke) => {
    validateStroke(stroke);
    const scale = widthScale === 1 ? {} : { width: positive11(positive11(stroke.options?.width ?? document.recipe.options.strokeWidth ?? (selected.role === "structure" ? 2.4 : defaults2[document.recipe.options.technique].width), "effective stroke width") * widthScale, "transformed stroke width") };
    const clip = geometryChanged && stroke.options?.clip !== void 0 ? { clip: stroke.options.clip.map(move) } : {};
    const options = stroke.options === void 0 && widthScale === 1 ? void 0 : { ...stroke.options, ...scale, ...clip };
    return {
      ...stroke,
      ...geometryChanged ? { points: stroke.points.map(move) } : {},
      ...options === void 0 ? {} : { options }
    };
  });
  return reviseVegetationDocument(document, { units: units.map((source2) => source2 === selected ? { ...source2, strokes } : source2) });
}
export {
  AUTHORED_CUN_TECHNIQUES,
  CUN_TECHNIQUES,
  REGION_CUN_TECHNIQUES,
  accumulateEdge,
  compileBarkRecipe,
  compileBrushRecipe,
  compileCunRecipe,
  compileDotRecipe,
  compileInkProcessRecipe,
  compilePointTextureRecipe,
  compileRockRecipe,
  compileStrokeGroupRecipe,
  compileSurfaceCunRecipe,
  compileVegetationRecipe,
  compileWaterProcessRecipe,
  composeInkScene,
  createBarkDocument,
  createBirdMacro,
  createBrushDocument,
  createBrushStroke,
  createCunDocument,
  createDotDocument,
  createDotMarks,
  createInkProcessDocument,
  createInkScene,
  createNoise1D,
  createPointTextureDocument,
  createRandom,
  createRockDocument,
  createRockForm,
  createRockMacro,
  createSplitVegetationUnit,
  createStrokeGroupDocument,
  createSurfaceCunDocument,
  createTreeMacro,
  createVegetationDocument,
  createWaterProcessDocument,
  getFractalNoise2D,
  getNoise1D,
  getNoise2D,
  isAuthoredCunTechnique,
  isRegionCunTechnique,
  jitterPath,
  pointInPolygon,
  poissonDiskSampling,
  prepareCanvasLayers,
  rasterizeInkProcess,
  renderCanvas,
  renderInkProcess,
  resamplePath,
  reviseBarkDocument,
  reviseBrushDocument,
  reviseCunDocument,
  reviseDotDocument,
  reviseInkProcessDocument,
  revisePointTextureDocument,
  reviseRockDocument,
  reviseStrokeGroupDocument,
  reviseSurfaceCunDocument,
  reviseVegetationDocument,
  reviseWaterProcessDocument,
  sampleBrushContact,
  sampleStrokePath,
  splitBristles,
  transformVegetationUnit,
  varyPressure
};
