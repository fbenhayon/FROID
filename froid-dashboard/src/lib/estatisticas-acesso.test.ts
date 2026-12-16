import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";

import { telaDeAcesso } from "./estatisticas-acesso";

const SRC = join(__dirname, "..");

function navegador(hostname: string, desligado = false) {
  const fetchFalso = vi.fn((_url: string, _init: RequestInit) => Promise.resolve(new Response()));
  vi.stubGlobal("fetch", fetchFalso);
  vi.stubGlobal("window", {
    location: {
      hostname,
      hash: "#/access/register?token=SEGREDO",
      href: `https://${hostname}/app/#/access/register?token=SEGREDO`,
    },
    localStorage: { getItem: () => (desligado ? "1" : null) },
    navigator: { language: "pt-BR" },
    screen: { width: 1280, height: 720 },
  });
  return fetchFalso;
}

const corpo = (f: ReturnType<typeof navegador>, i = 0) =>
  JSON.parse(String(f.mock.calls[i][1].body));

beforeEach(() => vi.resetModules());
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("em que tela a pessoa chegou", () => {
  it("separa o cadastro do login, que são o mesmo componente", () => {
    expect(telaDeAcesso("#/login", "entrar")).toBe("login");
    expect(telaDeAcesso("#/access/register", "entrar")).toBe("cadastro");
    expect(telaDeAcesso("#/access/register?x=1", "entrar")).toBe("cadastro");
    expect(telaDeAcesso("#/registrar", "criar")).toBe("cadastro");
    expect(telaDeAcesso("#/pacientes/123", "entrar")).toBe("login");
  });
});

describe("o que sai do navegador", () => {
  it("leva só o nome fixo da tela, nunca a URL", async () => {
    const f = navegador("www.froid.com.br");
    const m = await import("./estatisticas-acesso");
    m.medirTelaDeAcesso("cadastro");
    expect(f).toHaveBeenCalledTimes(1);
    expect(f.mock.calls[0][0]).toBe("/umami/api/send");
    expect(corpo(f).payload.url).toBe("/app/cadastro");
    expect(corpo(f).payload.name).toBeUndefined();
    expect(String(f.mock.calls[0][1].body)).not.toContain("SEGREDO");
  });

  it("evento leva nome", async () => {
    const f = navegador("www.froid.com.br");
    const m = await import("./estatisticas-acesso");
    m.medirEventoDeAcesso("app-aba-criar-acesso");
    expect(corpo(f).payload.name).toBe("app-aba-criar-acesso");
  });

  it("não envia fora do domínio do site nem com a contagem desligada", async () => {
    const local = navegador("localhost");
    (await import("./estatisticas-acesso")).medirTelaDeAcesso("login");
    expect(local).not.toHaveBeenCalled();
    vi.resetModules();
    const desligado = navegador("www.froid.com.br", true);
    (await import("./estatisticas-acesso")).medirTelaDeAcesso("login");
    expect(desligado).not.toHaveBeenCalled();
  });

  it("a remontagem imediata não conta duas vezes; outra visita conta", async () => {
    vi.useFakeTimers();
    const f = navegador("www.froid.com.br");
    const m = await import("./estatisticas-acesso");
    m.medirTelaDeAcesso("login");
    m.medirTelaDeAcesso("login");
    expect(f).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(6_000);
    m.medirTelaDeAcesso("login");
    expect(f).toHaveBeenCalledTimes(2);
  });

  it("falha da estatística não atrapalha quem quer entrar", async () => {
    navegador("www.froid.com.br");
    vi.stubGlobal("fetch", () => { throw new Error("sem rede"); });
    const m = await import("./estatisticas-acesso");
    expect(() => m.medirTelaDeAcesso("login")).not.toThrow();
  });
});

describe("a fronteira", () => {
  it("só a LoginPage usa a medição: paciente, avaliação e convite ficam de fora", () => {
    const usam: string[] = [];
    const varrer = (dir: string) => {
      for (const nome of readdirSync(dir)) {
        const caminho = join(dir, nome);
        if (statSync(caminho).isDirectory()) varrer(caminho);
        else if (/\.tsx?$/.test(nome) && !nome.startsWith("estatisticas-acesso")
          && readFileSync(caminho, "utf-8").includes("estatisticas-acesso")) usam.push(nome);
      }
    };
    varrer(SRC);
    expect(usam).toEqual(["LoginPage.tsx"]);
  });

  it("o painel não carrega o script automático do Umami", () => {
    const html = readFileSync(join(SRC, "..", "index.html"), "utf-8");
    expect(html).not.toMatch(/umami/i);
  });
});
