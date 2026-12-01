import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { join } from "node:path";

import { impactoNasEquipes, interpretarListaDeFuncoes, totaisDaFuncao } from "./nr1-funcoes";

const lojas = [
  { unit_id: "l1", name: "Loja Centro", external_code: "LJ001", headcount: 8 },
  { unit_id: "l2", name: "Loja Norte", external_code: "", headcount: 11 },
];
const funcoes = [
  { unit_id: "g", name: "Gerente de loja" },
  { unit_id: "s", name: "Subgerente" },
];

describe("lista colada estabelecimento;função;pessoas", () => {
  it("casa por nome ou código, em qualquer separador", () => {
    const { celulas, naoEncontradas } = interpretarListaDeFuncoes(
      "Loja Centro;Gerente de loja;1\nLJ001\tSubgerente\t1\nloja norte,gerente de loja,2",
      lojas,
      funcoes,
    );
    expect(naoEncontradas).toEqual([]);
    expect(celulas).toEqual([
      { funcao: "g", endereco: "l1", pessoas: 1 },
      { funcao: "s", endereco: "l1", pessoas: 1 },
      { funcao: "g", endereco: "l2", pessoas: 2 },
    ]);
  });

  it("linha que não casa volta para a tela, em vez de sumir", () => {
    const { celulas, naoEncontradas } = interpretarListaDeFuncoes(
      "Loja Sul;Gerente de loja;1\nLoja Centro;Diretor;1\nLoja Centro;Gerente de loja;x",
      lojas,
      funcoes,
    );
    expect(celulas).toEqual([]);
    expect(naoEncontradas).toHaveLength(3);
  });
});

describe("efeito da liderança sobre a equipe de cada loja", () => {
  it("avisa a equipe que cai abaixo do piso e o número que excede o efetivo", () => {
    const impacto = impactoNasEquipes(
      lojas,
      { g: { l1: 1, l2: 1 }, s: { l1: 1, l2: 20 } },
      10,
    );
    const centro = impacto.find((i) => i.unit_id === "l1")!;
    const norte = impacto.find((i) => i.unit_id === "l2")!;
    expect(centro).toMatchObject({ lideranca: 2, equipe: 6, equipePequena: true, excede: false });
    expect(norte).toMatchObject({ lideranca: 21, excede: true });
  });

  it("sem liderança separada, nada é avisado", () => {
    const impacto = impactoNasEquipes(lojas, {}, 10);
    expect(impacto.every((i) => !i.equipePequena && !i.excede)).toBe(true);
  });

  it("totais contam só células com gente", () => {
    expect(totaisDaFuncao({ g: { l1: 1, l2: 0 } }, "g")).toEqual({ pessoas: 1, estabelecimentos: 1 });
  });
});

describe("a tela de campanha não fabrica ausência", () => {
  // 01/12/2026, teste do dono na empresa de teste: uma recusa de permissão
  // derrubava as três leituras, e a tela dizia "Nenhum estabelecimento
  // cadastrado" e "Nenhum publicado" a quem tinha 40 lojas.
  const campanha = readFileSync(join(__dirname, "..", "pages", "Nr1Campaign.tsx"), "utf-8");

  it("as leituras são independentes", () => {
    expect(campanha).toContain("await Promise.allSettled([");
  });

  it("quem sai da campanha para a estrutura tem o caminho de volta", () => {
    const cadastro = readFileSync(join(__dirname, "..", "pages", "Nr1CompanyOnboarding.tsx"), "utf-8");
    expect(campanha).not.toMatch(/to="\/access\/empresa"/);
    expect(campanha).toContain('to="/access/empresa?voltar=campanha"');
    expect(cadastro).toContain('parametrosDaUrl.get("voltar") === "campanha"');
    expect(cadastro).toContain("← Voltar à campanha");
  });

  it("vazio só é afirmado quando a lista foi lida", () => {
    expect(campanha).toContain("{unidadesLidas && !estabelecimentos.length && (");
    expect(campanha).toContain(
      'instrumentosLidos ? "Nenhum publicado" : "Não foi possível ler os instrumentos"',
    );
  });
});

describe("a etapa no cadastro e no valor", () => {
  const cadastro = readFileSync(join(__dirname, "..", "pages", "Nr1CompanyOnboarding.tsx"), "utf-8");
  const componente = readFileSync(
    join(__dirname, "..", "components", "nr1", "FuncoesLideranca.tsx"),
    "utf-8",
  );

  it("a etapa existe entre Setores e Valor", () => {
    expect(cadastro).toContain('"Setores", "Grupos por função", "Valor", "Conferência"');
    expect(cadastro).toContain("<FuncoesLideranca");
  });

  it("o adicional nasce desmarcado e o servidor recebe a escolha, não o valor", () => {
    expect(cadastro).toMatch(
      /const \[contratarGovernanca, setContratarGovernanca\] = useState\(false\)/,
    );
    expect(cadastro).toContain("leitura_governanca: Boolean(contratarGovernanca && governanca?.adicional)");
  });

  it("a implantação aparece com o adicional, vinda do servidor", () => {
    // Escalonamento de 01/12/2026: percentual por número de grupos e
    // implantação cobrada na entrega do primeiro relatório (pricing_nr1).
    expect(cadastro).toContain("governanca.adicional.setupLabel");
    expect(cadastro).toContain("na entrega do primeiro relatório");
    expect(cadastro).not.toMatch(/\b(30|40|50)\s?%/);
  });

  it("nenhum limite escrito na tela", () => {
    // 20 e 40 vêm do servidor (leitura_governanca.py); o piso do recorte, de
    // nr1-representatividade.
    // (classes do Tailwind como `w-20` não são limite; texto e comparação são)
    expect(componente).not.toMatch(/\b(20|40)\s+(pessoas|estabelecimentos)/);
    expect(componente).not.toMatch(/[<>]=?\s*(20|40)\b/);
    expect(componente).toContain("resumo.pessoas_na_funcao_minimas");
    expect(componente).toContain("resumo.estabelecimentos_minimos");
  });

  it("não deixa salvar com mais gente nas funções do que no estabelecimento", () => {
    expect(componente).toContain("disabled={!alteradas.size || salvando || excedentes.length > 0}");
  });
});
