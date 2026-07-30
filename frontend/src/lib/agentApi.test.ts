import { http, HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";
import { AgentApiError, parseSseChunk, streamQuery } from "./agentApi";
import { server } from "../test/server";

const encoder = new TextEncoder();

describe("parseSseChunk", () => {
  it("解析多行 data 事件并忽略非 data 字段", () => {
    expect(parseSseChunk('event: message\ndata: {"type":"result",\ndata: "data":[]}')).toEqual({
      type: "result",
      data: [],
    });
  });

  it("把非法 JSON 转成可展示错误", () => {
    expect(parseSseChunk("data: {broken")).toEqual({
      type: "error",
      message: "无法解析后端事件：{broken",
    });
  });

  it("忽略空事件", () => expect(parseSseChunk("event: ping")).toBeNull());
});

describe("streamQuery", () => {
  it("处理分片事件和没有双换行结尾的尾事件", async () => {
    server.use(
      http.post("/api/query", () => {
        const body = new ReadableStream({
          start(controller) {
            controller.enqueue(encoder.encode('data: {"type":"progress","step":"检索","status":"running"}\n'));
            controller.enqueue(encoder.encode('\ndata: {"type":"result","data":[]}'));
            controller.close();
          },
        });
        return new HttpResponse(body, { headers: { "Content-Type": "text/event-stream" } });
      }),
    );
    const onEvent = vi.fn();

    await streamQuery("本月销售额", { onEvent });

    expect(onEvent).toHaveBeenCalledTimes(2);
    expect(onEvent).toHaveBeenLastCalledWith({ type: "result", data: [] });
  });

  it.each([401, 403, 429, 503])("保留 HTTP %s 错误", async (status) => {
    server.use(
      http.post("/api/query", () =>
        HttpResponse.json({ code: "gateway_rejected", message: "请求被拒绝" }, { status }),
      ),
    );

    await expect(streamQuery("查询", { onEvent: vi.fn() })).rejects.toMatchObject({
      name: "AgentApiError",
      status,
      code: "gateway_rejected",
      message: "请求被拒绝",
    });
  });

  it("支持取消进行中的请求", async () => {
    server.use(
      http.post("/api/query", async ({ request }) => {
        await new Promise<void>((resolve) => request.signal.addEventListener("abort", () => resolve()));
        return HttpResponse.text("");
      }),
    );
    const controller = new AbortController();
    const request = streamQuery("慢查询", { signal: controller.signal, onEvent: vi.fn() });

    controller.abort();

    await expect(request).rejects.toMatchObject({ name: "AbortError" });
  });

  it("拒绝缺少响应体的成功响应", async () => {
    const originalFetch = globalThis.fetch;
    globalThis.fetch = vi.fn().mockResolvedValue(new Response(null, { status: 200 }));
    await expect(streamQuery("查询", { onEvent: vi.fn() })).rejects.toThrow("流式响应");
    globalThis.fetch = originalFetch;
  });
});
