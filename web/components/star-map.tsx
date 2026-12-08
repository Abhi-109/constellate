"use client";

import {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useMemo,
  useRef,
  useState,
} from "react";
import { select } from "d3-selection";
import {
  zoom,
  zoomIdentity,
  type ZoomBehavior,
  type ZoomTransform,
} from "d3-zoom";

import { labelAt, labelBudget, layoutLabels, type PlacedLabel } from "@/lib/labels";
import {
  buildTopicVisuals,
  computeBounds,
  fitTransform,
  starGroups,
  topicCentroids,
} from "@/lib/stars";
import type { PaperPoint, TopicRow } from "@/lib/types";

export interface StarMapHandle {
  flyTo: (worldX: number, worldY: number, zoomFactor?: number) => void;
  reset: () => void;
}

interface StarMapProps {
  points: PaperPoint[];
  topics: TopicRow[];
  selectedPaperId: string | null;
  onSelectPaper: (id: string) => void;
  onSelectTopic: (id: number) => void;
  twinkle: boolean;
  reducedMotion: boolean;
}

interface Size {
  width: number;
  height: number;
}

const MIN_ZOOM = 0.4;
const MAX_ZOOM = 80;
const CLICK_SLOP = 5;
const HOVER_RADIUS = 12;

function clamp(value: number, min: number, max: number): number {
  return Math.min(Math.max(value, min), max);
}

function easeInOut(t: number): number {
  return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
}

export const StarMap = forwardRef<StarMapHandle, StarMapProps>(function StarMap(
  {
    points,
    topics,
    selectedPaperId,
    onSelectPaper,
    onSelectTopic,
    twinkle,
    reducedMotion,
  },
  ref,
) {
  const wrapRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const tooltipRef = useRef<HTMLDivElement>(null);
  const zoomRef = useRef<ZoomBehavior<HTMLCanvasElement, unknown> | null>(null);
  const transformRef = useRef<ZoomTransform>(zoomIdentity);
  const frameRef = useRef<number | null>(null);
  const sizeRef = useRef<Size>({ width: 0, height: 0 });
  const labelsRef = useRef<PlacedLabel[]>([]);
  const hoverIdRef = useRef<string | null>(null);
  const fittedRef = useRef(false);
  const dragRef = useRef<{ x: number; y: number } | null>(null);

  const [size, setSize] = useState<Size>({ width: 0, height: 0 });
  const [hoverId, setHoverId] = useState<string | null>(null);
  const [hoverTitle, setHoverTitle] = useState("");

  const visuals = useMemo(() => buildTopicVisuals(topics), [topics]);
  const groups = useMemo(() => starGroups(points, visuals), [points, visuals]);
  const centroids = useMemo(() => topicCentroids(points), [points]);
  const bounds = useMemo(() => computeBounds(points), [points]);
  const selectedPoint = useMemo(
    () => points.find((point) => point.id === selectedPaperId) ?? null,
    [points, selectedPaperId],
  );

  useEffect(() => {
    sizeRef.current = size;
  }, [size]);

  // Keep the latest props reachable from the rAF loop without re-subscribing.
  const latestRef = useRef({
    points,
    visuals,
    groups,
    centroids,
    selectedPoint,
    twinkle,
    reducedMotion,
  });
  latestRef.current = {
    points,
    visuals,
    groups,
    centroids,
    selectedPoint,
    twinkle,
    reducedMotion,
  };

  // --- sizing -------------------------------------------------------------
  useEffect(() => {
    const wrap = wrapRef.current;
    if (!wrap) return;
    const measure = () => {
      const rect = wrap.getBoundingClientRect();
      setSize({ width: rect.width, height: rect.height });
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(wrap);
    return () => observer.disconnect();
  }, []);

  // --- drawing ------------------------------------------------------------
  const draw = useCallback(() => {
    const canvas = canvasRef.current;
    const context = canvas?.getContext("2d");
    const { width, height } = sizeRef.current;
    if (!canvas || !context || width === 0 || height === 0) return;

    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    if (canvas.width !== Math.round(width * dpr)) canvas.width = Math.round(width * dpr);
    if (canvas.height !== Math.round(height * dpr)) canvas.height = Math.round(height * dpr);
    canvas.style.width = `${width}px`;
    canvas.style.height = `${height}px`;

    const latest = latestRef.current;
    const transform = transformRef.current;
    const now = performance.now();
    const animate = latest.twinkle && !latest.reducedMotion;
    const fontSize = clamp(9 + Math.log2(transform.k + 1) * 1.6, 10, 16);

    context.setTransform(dpr, 0, 0, dpr, 0, 0);
    context.clearRect(0, 0, width, height);

    // Stars. `lighter` makes dense constellations glow without extra passes.
    context.globalCompositeOperation = "lighter";
    const baseRadius = clamp(1.1 + Math.log2(transform.k + 1) * 0.5, 1.2, 4);
    for (const group of latest.groups) {
      const isNoise = group.topicId === null;
      const pulse = animate
        ? 0.16 * Math.sin(now / 1100 + (group.phase * Math.PI) / 2)
        : 0;
      const alpha = clamp((isNoise ? 0.24 : 0.82) + pulse, 0.06, 1);
      context.fillStyle =
        group.hue === null
          ? `rgba(186, 198, 224, ${alpha.toFixed(3)})`
          : `hsla(${group.hue}, ${group.saturation}%, ${group.lightness}%, ${alpha.toFixed(3)})`;
      const radius = isNoise ? baseRadius * 0.62 : baseRadius;
      const { xs, ys } = group;
      for (let index = 0; index < xs.length; index += 1) {
        const x = xs[index];
        const y = ys[index];
        const screenX = x * transform.k + transform.x;
        if (screenX < -4 || screenX > width + 4) continue;
        const screenY = y * transform.k + transform.y;
        if (screenY < -4 || screenY > height + 4) continue;
        context.fillRect(screenX - radius / 2, screenY - radius / 2, radius, radius);
      }
    }
    context.globalCompositeOperation = "source-over";

    // Labels, biggest topic first, revealed as the user zooms in.
    const budget = labelBudget(transform.k);
    const candidates = [];
    for (const [topicId, centroid] of latest.centroids) {
      const visual = latest.visuals.get(topicId);
      if (!visual) continue;
      const x = centroid.x * transform.k + transform.x;
      const y = centroid.y * transform.k + transform.y;
      if (x < -40 || x > width + 40 || y < -40 || y > height + 40) continue;
      candidates.push({ id: topicId, name: visual.name, count: visual.count, x, y });
    }
    // Measure with the real font: the glyph estimate under-counts bold text,
    // which used to let neighbouring labels paint over each other.
    context.textAlign = "center";
    context.textBaseline = "middle";
    context.font = `600 ${fontSize}px ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif`;
    const labels = layoutLabels(candidates, {
      width,
      height,
      fontSize,
      budget,
      measure: (text) => context.measureText(text).width,
    });
    labelsRef.current = labels;

    for (const label of labels) {
      const visual = latest.visuals.get(label.id);
      if (!visual) continue;
      const x = label.left + label.width / 2;
      const y = label.top + label.height / 2;
      context.shadowColor = "rgba(2, 4, 12, 0.95)";
      context.shadowBlur = 6;
      context.fillStyle = "rgba(232, 238, 255, 0.92)";
      context.fillText(label.name, x, y);
      context.shadowBlur = 0;
    }

    // Selected paper: a small ring so the user can find it again.
    if (latest.selectedPoint) {
      const x = latest.selectedPoint.map_x * transform.k + transform.x;
      const y = latest.selectedPoint.map_y * transform.k + transform.y;
      context.beginPath();
      context.arc(x, y, 7, 0, Math.PI * 2);
      context.strokeStyle = "rgba(255, 255, 255, 0.95)";
      context.lineWidth = 1.5;
      context.stroke();
      context.beginPath();
      context.arc(x, y, 12, 0, Math.PI * 2);
      context.strokeStyle = "rgba(255, 255, 255, 0.25)";
      context.stroke();
    }
  }, []);

  const drawRef = useRef(draw);
  drawRef.current = draw;

  const scheduleDraw = useCallback(() => {
    if (frameRef.current !== null) return;
    frameRef.current = requestAnimationFrame(() => {
      frameRef.current = null;
      drawRef.current();
    });
  }, []);

  // --- d3 zoom ------------------------------------------------------------
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const behavior = zoom<HTMLCanvasElement, unknown>()
      .scaleExtent([MIN_ZOOM, MAX_ZOOM])
      .on("zoom", (event) => {
        transformRef.current = event.transform;
        scheduleDraw();
      });
    const selection = select(canvas);
    selection.call(behavior);
    zoomRef.current = behavior;
    selection.call(behavior.transform, transformRef.current);
    return () => {
      selection.on(".zoom", null);
      zoomRef.current = null;
    };
  }, [scheduleDraw]);

  // --- initial fit / redraw ----------------------------------------------
  useEffect(() => {
    if (size.width === 0 || size.height === 0) return;
    const canvas = canvasRef.current;
    const behavior = zoomRef.current;
    if (!canvas || !behavior) return;
    if (!fittedRef.current) {
      const fit = fitTransform(bounds, size.width, size.height);
      const transform = zoomIdentity.translate(fit.x, fit.y).scale(fit.k);
      transformRef.current = transform;
      select(canvas).call(behavior.transform, transform);
      fittedRef.current = true;
    }
    scheduleDraw();
  }, [size, bounds, scheduleDraw]);

  // Redraw when the data or selection changes.
  useEffect(() => {
    scheduleDraw();
  }, [groups, selectedPoint, scheduleDraw]);

  // --- twinkle ------------------------------------------------------------
  useEffect(() => {
    if (!twinkle || reducedMotion) return;
    let frame = 0;
    const loop = () => {
      drawRef.current();
      frame = requestAnimationFrame(loop);
    };
    frame = requestAnimationFrame(loop);
    return () => cancelAnimationFrame(frame);
  }, [twinkle, reducedMotion]);

  // --- transforms ---------------------------------------------------------
  const applyTransform = useCallback((transform: ZoomTransform) => {
    const canvas = canvasRef.current;
    const behavior = zoomRef.current;
    if (!canvas || !behavior) return;
    transformRef.current = transform;
    select(canvas).call(behavior.transform, transform);
  }, []);

  const reset = useCallback(() => {
    const { width, height } = sizeRef.current;
    const fit = fitTransform(bounds, width, height);
    applyTransform(zoomIdentity.translate(fit.x, fit.y).scale(fit.k));
  }, [bounds, applyTransform]);

  const flyTo = useCallback(
    (worldX: number, worldY: number, zoomFactor = 6) => {
      const { width, height } = sizeRef.current;
      const k = clamp(zoomFactor, MIN_ZOOM, MAX_ZOOM);
      const target = zoomIdentity
        .translate(width / 2, height / 2)
        .scale(k)
        .translate(-worldX, -worldY);

      if (reducedMotion) {
        applyTransform(target);
        return;
      }
      const from = transformRef.current;
      const start = performance.now();
      const duration = 650;
      const step = () => {
        const progress = Math.min((performance.now() - start) / duration, 1);
        const eased = easeInOut(progress);
        const next = zoomIdentity
          .translate(
            from.x + (target.x - from.x) * eased,
            from.y + (target.y - from.y) * eased,
          )
          .scale(from.k + (target.k - from.k) * eased);
        applyTransform(next);
        if (progress < 1) requestAnimationFrame(step);
      };
      requestAnimationFrame(step);
    },
    [applyTransform, reducedMotion],
  );

  useImperativeHandle(ref, () => ({ flyTo, reset }), [flyTo, reset]);

  // --- pointer interaction ------------------------------------------------
  const nearestPoint = useCallback(
    (x: number, y: number, radius: number) => {
      const transform = transformRef.current;
      let best: PaperPoint | null = null;
      let bestDistance = radius;
      for (const point of latestRef.current.points) {
        const screenX = point.map_x * transform.k + transform.x;
        const screenY = point.map_y * transform.k + transform.y;
        const distance = Math.hypot(screenX - x, screenY - y);
        if (distance < bestDistance) {
          best = point;
          bestDistance = distance;
        }
      }
      return best;
    },
    [],
  );

  const handlePointerMove = (event: React.PointerEvent<HTMLCanvasElement>) => {
    if (event.pointerType === "touch") return;
    const canvas = event.currentTarget;
    const rect = canvas.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const y = event.clientY - rect.top;

    const tooltip = tooltipRef.current;
    if (tooltip) {
      tooltip.style.transform = `translate(${x + 14}px, ${y + 12}px)`;
    }

    const point = nearestPoint(x, y, HOVER_RADIUS);
    const id = point?.id ?? null;
    if (id !== hoverIdRef.current) {
      hoverIdRef.current = id;
      setHoverId(id);
      setHoverTitle(point?.title ?? "");
    }
  };

  const handlePointerLeave = () => {
    hoverIdRef.current = null;
    setHoverId(null);
  };

  const handlePointerDown = (event: React.PointerEvent<HTMLCanvasElement>) => {
    dragRef.current = { x: event.clientX, y: event.clientY };
  };

  const handlePointerUp = (event: React.PointerEvent<HTMLCanvasElement>) => {
    const start = dragRef.current;
    dragRef.current = null;
    if (!start) return;
    if (Math.hypot(event.clientX - start.x, event.clientY - start.y) > CLICK_SLOP) {
      return;
    }
    const rect = event.currentTarget.getBoundingClientRect();
    const x = event.clientX - rect.left;
    const y = event.clientY - rect.top;

    const label = labelAt(labelsRef.current, x, y);
    if (label) {
      onSelectTopic(label.id);
      return;
    }
    const point = nearestPoint(x, y, HOVER_RADIUS);
    if (point) onSelectPaper(point.id);
  };

  const handleKeyDown = (event: React.KeyboardEvent<HTMLCanvasElement>) => {
    const { width, height } = sizeRef.current;
    const transform = transformRef.current;
    const step = 70;
    let next: ZoomTransform | null = null;

    if (event.key === "ArrowLeft") next = zoomIdentity.translate(transform.x + step, transform.y).scale(transform.k);
    else if (event.key === "ArrowRight") next = zoomIdentity.translate(transform.x - step, transform.y).scale(transform.k);
    else if (event.key === "ArrowUp") next = zoomIdentity.translate(transform.x, transform.y + step).scale(transform.k);
    else if (event.key === "ArrowDown") next = zoomIdentity.translate(transform.x, transform.y - step).scale(transform.k);
    else if (event.key === "+" || event.key === "=") {
      const k = clamp(transform.k * 1.35, MIN_ZOOM, MAX_ZOOM);
      next = zoomIdentity
        .translate(width / 2 - ((width / 2 - transform.x) * k) / transform.k, height / 2 - ((height / 2 - transform.y) * k) / transform.k)
        .scale(k);
    } else if (event.key === "-") {
      const k = clamp(transform.k / 1.35, MIN_ZOOM, MAX_ZOOM);
      next = zoomIdentity
        .translate(width / 2 - ((width / 2 - transform.x) * k) / transform.k, height / 2 - ((height / 2 - transform.y) * k) / transform.k)
        .scale(k);
    } else if (event.key === "0" || event.key.toLowerCase() === "r") {
      reset();
      event.preventDefault();
      return;
    }

    if (next) {
      applyTransform(next);
      event.preventDefault();
    }
  };

  return (
    <div className="map" ref={wrapRef}>
      <canvas
        ref={canvasRef}
        className="map-canvas"
        tabIndex={0}
        role="img"
        aria-label="Star map of arXiv papers. Drag to pan, scroll or pinch to zoom, arrow keys to pan, plus and minus to zoom, 0 to reset. Select a topic in the lists for the same information."
        onPointerMove={handlePointerMove}
        onPointerLeave={handlePointerLeave}
        onPointerDown={handlePointerDown}
        onPointerUp={handlePointerUp}
        onKeyDown={handleKeyDown}
      />
      <div
        ref={tooltipRef}
        className={`map-tooltip${hoverId ? " is-visible" : ""}`}
        aria-hidden="true"
      >
        {hoverTitle}
      </div>
      <p className="map-hint" aria-hidden="true">
        drag to pan · scroll or pinch to zoom · click a star
      </p>
    </div>
  );
});
