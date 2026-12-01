import React, { useCallback, useEffect, useMemo, useState } from "react";

import { apiUrl } from "../../lib/api";
import {
  impactoNasEquipes,
  interpretarListaDeFuncoes,
  totaisDaFuncao,
  type EnderecoDaFuncao,
  type MatrizDeFuncoes,
} from "../../lib/nr1-funcoes";
import { exigeCenso, exigidoNoRecorte, PISO_RECORTE } from "../../lib/nr1-representatividade";

/**
 * Funções de liderança — Leitura de Governança.
 *
 * A liderança (gerentes, subgerentes, supervisores) lida por FUNÇÃO,
 * atravessando os estabelecimentos. Esta tela diz ao servidor em quais
 * estabelecimentos cada função existe e com quantas pessoas
 * (organization_unit_coverage, migration 059). Sem isso o resultado da função
 * sairia do inventário sem dizer onde está o risco, e o servidor recusa
 * convite para ela.
 *
 * Os limites (estabelecimentos e pessoas por função) vêm do servidor, que os
 * lê de leitura_governanca.py. A tela não escreve nenhum.
 */

type Situacao = {
  atravessa: boolean;
  lida_separadamente: boolean;
  convidavel: boolean;
  motivo: string;
};

type FuncaoDoServidor = Situacao & {
  unit_id: string;
  name: string;
  headcount: number;
  establishments: number;
  people: number;
  coverage: Array<{ establishment_unit_id: string; name: string; headcount: number }>;
};

export type ResumoDaGovernanca = {
  nome: string;
  estabelecimentos_minimos: number;
  pessoas_na_funcao_minimas: number;
  estabelecimentos: number;
  disponivel: boolean;
  funcoes: FuncaoDoServidor[];
  adicional: null | {
    grupos: number;
    setupCents: number;
    setupLabel: string;
    monthlyAddonCents: number;
    monthlyAddonLabel: string;
    monthlyTotalWithAddonCents: number;
    monthlyTotalWithAddonLabel: string;
  };
  motivo: string;
};

async function chamar(caminho: string, init?: RequestInit) {
  const resposta = await fetch(apiUrl(caminho), {
    ...init,
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${localStorage.getItem("froid_token") || ""}`,
      ...(init?.headers || {}),
    },
  });
  const texto = await resposta.text();
  const corpo = texto ? JSON.parse(texto) : {};
  if (!resposta.ok) throw new Error(corpo?.detail || `falha ${resposta.status}`);
  return corpo;
}

export function matrizDoServidor(funcoes: FuncaoDoServidor[]): MatrizDeFuncoes {
  const matriz: MatrizDeFuncoes = {};
  for (const funcao of funcoes) {
    matriz[funcao.unit_id] = {};
    for (const item of funcao.coverage) {
      matriz[funcao.unit_id][item.establishment_unit_id] = item.headcount;
    }
  }
  return matriz;
}

type Props = {
  organizationId: string;
  estabelecimentos: EnderecoDaFuncao[];
  /** Chamado depois de criar função ou salvar a cobertura. */
  onAlterou?: () => void;
};

export const FuncoesLideranca: React.FC<Props> = ({
  organizationId,
  estabelecimentos,
  onAlterou,
}) => {
  const [resumo, setResumo] = useState<ResumoDaGovernanca | null>(null);
  const [matriz, setMatriz] = useState<MatrizDeFuncoes>({});
  const [alteradas, setAlteradas] = useState<Set<string>>(new Set());
  const [erro, setErro] = useState("");
  const [aviso, setAviso] = useState("");
  const [salvando, setSalvando] = useState(false);
  const [novaFuncao, setNovaFuncao] = useState("");
  const [filtro, setFiltro] = useState("");
  const [lote, setLote] = useState({ funcao: "", pessoas: "1" });
  const [lista, setLista] = useState("");
  const [naoEncontradas, setNaoEncontradas] = useState<string[]>([]);

  const carregar = useCallback(async () => {
    if (!organizationId) return;
    try {
      const dados = (await chamar(
        `/api/organizations/${organizationId}/nr1/leitura-governanca`,
      )) as ResumoDaGovernanca;
      setResumo(dados);
      setMatriz(matrizDoServidor(dados.funcoes));
      setAlteradas(new Set());
      setErro("");
    } catch (e) {
      setErro(String((e as Error).message));
    }
  }, [organizationId]);

  useEffect(() => {
    void carregar();
  }, [carregar]);

  const funcoes = resumo?.funcoes || [];

  const alterar = (funcao: string, endereco: string, pessoas: number) => {
    setMatriz((atual) => ({
      ...atual,
      [funcao]: { ...(atual[funcao] || {}), [endereco]: Math.max(0, pessoas || 0) },
    }));
    setAlteradas((atual) => new Set(atual).add(funcao));
  };

  const criarFuncao = async () => {
    const nome = novaFuncao.trim();
    if (!nome) return;
    setErro("");
    try {
      await chamar(`/api/organizations/${organizationId}/nr1/units`, {
        method: "POST",
        body: JSON.stringify({ unit_type: "exposure_group", name: nome, headcount: 0 }),
      });
      setNovaFuncao("");
      await carregar();
      onAlterou?.();
    } catch (e) {
      setErro(String((e as Error).message));
    }
  };

  const aplicarLote = () => {
    const pessoas = Number(lote.pessoas);
    if (!lote.funcao || !Number.isInteger(pessoas) || pessoas < 0) return;
    setMatriz((atual) => {
      const coluna = { ...(atual[lote.funcao] || {}) };
      for (const endereco of estabelecimentos) coluna[endereco.unit_id] = pessoas;
      return { ...atual, [lote.funcao]: coluna };
    });
    setAlteradas((atual) => new Set(atual).add(lote.funcao));
  };

  const aplicarLista = () => {
    const { celulas, naoEncontradas: falhas } = interpretarListaDeFuncoes(
      lista,
      estabelecimentos,
      funcoes,
    );
    setNaoEncontradas(falhas);
    if (!celulas.length) return;
    setMatriz((atual) => {
      const nova = { ...atual };
      for (const c of celulas) nova[c.funcao] = { ...(nova[c.funcao] || {}), [c.endereco]: c.pessoas };
      return nova;
    });
    setAlteradas((atual) => {
      const nova = new Set(atual);
      for (const c of celulas) nova.add(c.funcao);
      return nova;
    });
    setLista("");
  };

  const impacto = useMemo(
    () => impactoNasEquipes(estabelecimentos, matriz, PISO_RECORTE),
    [estabelecimentos, matriz],
  );
  const excedentes = impacto.filter((i) => i.excede);
  const equipesPequenas = impacto.filter((i) => i.equipePequena);

  const salvar = async () => {
    if (excedentes.length) return;
    setSalvando(true);
    setErro("");
    setAviso("");
    try {
      for (const funcao of alteradas) {
        const coverage = Object.entries(matriz[funcao] || {})
          .filter(([, pessoas]) => pessoas > 0)
          .map(([establishment_unit_id, headcount]) => ({ establishment_unit_id, headcount }));
        await chamar(`/api/organizations/${organizationId}/nr1/units/${funcao}/coverage`, {
          method: "PUT",
          body: JSON.stringify({ coverage }),
        });
      }
      await carregar();
      setAviso("Funções salvas.");
      onAlterou?.();
    } catch (e) {
      setErro(String((e as Error).message));
    } finally {
      setSalvando(false);
    }
  };

  if (!resumo) {
    return erro ? (
      <p className="rounded border border-red-900 bg-red-950 p-3 text-sm text-red-100">{erro}</p>
    ) : (
      <p className="text-sm text-slate-400">Lendo as funções cadastradas…</p>
    );
  }

  const minimo = resumo.pessoas_na_funcao_minimas;
  const visiveis = estabelecimentos.filter((e) =>
    !filtro.trim() ? true : e.name.toLowerCase().includes(filtro.trim().toLowerCase()),
  );

  return (
    <div className="space-y-5">
      <div className="max-w-3xl space-y-2 text-sm leading-6 text-slate-300">
        <p>
          Um grupo por <strong>função</strong> atravessa os estabelecimentos: a
          liderança (gerentes, subgerentes, supervisores) ou uma atividade de
          linha de frente (atendimento, vendas, consultoria, operação). O
          resultado de cada grupo entra no inventário de cada estabelecimento
          onde ele existe. É a {resumo.nome}, um serviço adicional e opcional: a
          avaliação por estabelecimento e setor atende à NR-1 sozinha.
        </p>
        <p className="text-xs text-slate-400">
          Cada pessoa responde em um único grupo: o seu grupo por função ou o
          setor da sua equipe. Um grupo que atravessa estabelecimentos precisa
          de ao menos <strong>{minimo} pessoas</strong>, o mesmo piso de
          anonimato de qualquer setor. Grupos pequenos só publicam com alta
          participação; o bloco 3 mostra quantas respostas cada um precisa.
          Prestadores e comissionados que atuam nas dependências da empresa
          entram no grupo da sua atividade (NR-1 1.5.8.1 e 1.5.8.1.2).
        </p>
      </div>

      {!resumo.disponivel && (
        <div className="rounded-lg border border-slate-700 bg-slate-950 p-4 text-sm text-slate-300">
          <p className="font-black text-slate-200">
            Disponível a partir de {resumo.estabelecimentos_minimos} estabelecimentos.
          </p>
          <p className="mt-1">
            A empresa tem {resumo.estabelecimentos} estabelecimento(s). Um grupo
            por função só existe quando atravessa endereços; num endereço só, o
            setor já faz esse papel. Siga para a próxima etapa.
          </p>
        </div>
      )}

      {resumo.disponivel && (
        <>
          <div className="rounded-lg border border-slate-700 bg-slate-950 p-4">
            <p className="text-sm font-black text-slate-200">1. Crie os grupos por função</p>
            <div className="mt-2 flex flex-wrap items-end gap-3">
              <label className="block min-w-[16rem] flex-1">
                <span className="text-xs font-black text-slate-300">Nome do grupo</span>
                <input
                  value={novaFuncao}
                  onChange={(e) => setNovaFuncao(e.target.value)}
                  placeholder="Gerente de loja, Venda de serviços, Atendimento..."
                  className="mt-1 w-full rounded-md border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100"
                />
              </label>
              <button
                type="button"
                disabled={!novaFuncao.trim()}
                onClick={() => void criarFuncao()}
                className="h-10 rounded-lg bg-amber-500 px-4 text-sm font-black text-amber-950 disabled:opacity-50"
              >
                Criar função
              </button>
            </div>
            <p className="mt-2 text-xs text-amber-200/80">
              Use o nível, e não a área: “Diretoria Jurídica” costuma ser uma
              pessoa só, e um grupo que é uma pessoa não protege ninguém.
            </p>
          </div>

          {funcoes.length > 0 && (
            <div className="rounded-lg border border-slate-700 bg-slate-950 p-4">
              <p className="text-sm font-black text-slate-200">
                2. Informe onde cada grupo existe e quantas pessoas ele tem em cada endereço
              </p>

              <div className="mt-3 flex flex-wrap items-end gap-3 text-xs">
                <span className="font-black text-slate-300">Preencher em lote:</span>
                <input
                  type="number"
                  min={0}
                  value={lote.pessoas}
                  onChange={(e) => setLote({ ...lote, pessoas: e.target.value })}
                  className="w-20 rounded-md border border-slate-700 bg-slate-950 px-2 py-1 text-sm text-slate-100"
                />
                <span className="text-slate-400">pessoa(s) em todos os estabelecimentos, na função</span>
                <select
                  value={lote.funcao}
                  onChange={(e) => setLote({ ...lote, funcao: e.target.value })}
                  className="rounded-md border border-slate-700 bg-slate-950 px-2 py-1 text-sm text-slate-100"
                >
                  <option value="">Selecione</option>
                  {funcoes.map((f) => (
                    <option key={f.unit_id} value={f.unit_id}>{f.name}</option>
                  ))}
                </select>
                <button
                  type="button"
                  disabled={!lote.funcao}
                  onClick={aplicarLote}
                  className="rounded-md border border-cyan-700 bg-cyan-950 px-3 py-1 font-black text-cyan-100 disabled:opacity-50"
                >
                  Aplicar
                </button>
              </div>

              <details className="mt-3 text-xs text-slate-300">
                <summary className="cursor-pointer font-black text-cyan-200">
                  Ou cole uma lista da planilha (estabelecimento;função;pessoas)
                </summary>
                <textarea
                  value={lista}
                  onChange={(e) => setLista(e.target.value)}
                  rows={5}
                  placeholder={"Loja Centro;Gerente de loja;1\nLoja Centro;Subgerente;1"}
                  className="mt-2 w-full rounded-md border border-slate-700 bg-slate-950 p-2 font-mono text-xs text-slate-100"
                />
                <button
                  type="button"
                  disabled={!lista.trim()}
                  onClick={aplicarLista}
                  className="mt-2 rounded-md border border-cyan-700 bg-cyan-950 px-3 py-1 font-black text-cyan-100 disabled:opacity-50"
                >
                  Aplicar lista
                </button>
                {naoEncontradas.length > 0 && (
                  <p className="mt-2 rounded border border-amber-900 bg-amber-950/40 p-2 text-amber-100">
                    {naoEncontradas.length} linha(s) não casaram com um
                    estabelecimento e uma função cadastrados, ou trazem número
                    inválido, e não foram aplicadas: {naoEncontradas.slice(0, 5).join(" · ")}
                    {naoEncontradas.length > 5 ? " …" : ""}
                  </p>
                )}
              </details>

              <input
                value={filtro}
                onChange={(e) => setFiltro(e.target.value)}
                placeholder="Filtrar estabelecimentos pelo nome"
                className="mt-3 w-full max-w-sm rounded-md border border-slate-700 bg-slate-950 px-3 py-1.5 text-sm text-slate-100"
              />

              <div className="mt-3 max-h-[28rem] overflow-auto rounded border border-slate-800">
                <table className="w-full text-sm">
                  <thead className="sticky top-0 bg-slate-900 text-left text-xs text-slate-300">
                    <tr>
                      <th className="px-3 py-2">Estabelecimento</th>
                      {funcoes.map((f) => (
                        <th key={f.unit_id} className="px-3 py-2 text-center">{f.name}</th>
                      ))}
                      <th className="px-3 py-2 text-center">Equipe</th>
                    </tr>
                  </thead>
                  <tbody>
                    {visiveis.map((endereco) => {
                      const linha = impacto.find((i) => i.unit_id === endereco.unit_id);
                      return (
                        <tr key={endereco.unit_id} className="border-t border-slate-800">
                          <td className="px-3 py-1.5 text-slate-200">{endereco.name}</td>
                          {funcoes.map((f) => (
                            <td key={f.unit_id} className="px-3 py-1.5 text-center">
                              <input
                                type="number"
                                min={0}
                                aria-label={`${f.name} em ${endereco.name}`}
                                value={matriz[f.unit_id]?.[endereco.unit_id] ?? 0}
                                onChange={(e) => alterar(f.unit_id, endereco.unit_id, Number(e.target.value))}
                                className="w-16 rounded border border-slate-700 bg-slate-950 px-1 py-0.5 text-center text-sm text-slate-100"
                              />
                            </td>
                          ))}
                          <td
                            className={`px-3 py-1.5 text-center text-xs ${
                              linha?.excede
                                ? "font-black text-red-300"
                                : linha?.equipePequena
                                  ? "text-amber-300"
                                  : "text-slate-400"
                            }`}
                          >
                            {linha ? linha.equipe : "—"}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                  <tfoot className="border-t-2 border-slate-600 bg-slate-900 text-xs">
                    <tr>
                      <td className="px-3 py-2 font-black text-slate-200">Total</td>
                      {funcoes.map((f) => {
                        const t = totaisDaFuncao(matriz, f.unit_id);
                        return (
                          <td key={f.unit_id} className="px-3 py-2 text-center text-slate-200">
                            {t.pessoas} pessoa(s)
                            <br />
                            {t.estabelecimentos} estab.
                          </td>
                        );
                      })}
                      <td />
                    </tr>
                  </tfoot>
                </table>
              </div>
            </div>
          )}

          {funcoes.length > 0 && (
            <div className="rounded-lg border border-slate-700 bg-slate-950 p-4 text-sm">
              <p className="font-black text-slate-200">3. O que acontece com esta estrutura</p>
              <ul className="mt-2 space-y-1.5">
                {funcoes.map((f) => {
                  const t = totaisDaFuncao(matriz, f.unit_id);
                  const atravessa = t.estabelecimentos > 1;
                  const lida = t.estabelecimentos === 1 || (atravessa && t.pessoas >= minimo);
                  // Quantas respostas o grupo precisa para publicar: a mesma
                  // regra de representatividade do banco (nr1-representatividade).
                  const exigidas = t.pessoas > 0 ? exigidoNoRecorte(t.pessoas) : null;
                  const respostas =
                    exigidas === null
                      ? ""
                      : exigeCenso(t.pessoas)
                        ? ` Para publicar, todas as ${t.pessoas} precisam responder.`
                        : ` Para publicar, precisa de ${exigidas} respostas.`;
                  return (
                    <li key={f.unit_id} className={lida ? "text-emerald-200" : "text-amber-200"}>
                      {lida ? "✓" : "✗"} <strong>{f.name}</strong> — {t.pessoas} pessoa(s) em{" "}
                      {t.estabelecimentos} estabelecimento(s):{" "}
                      {t.estabelecimentos === 0
                        ? "informe onde o grupo existe; sem isso ele não recebe convite."
                        : !atravessa
                          ? `grupo de um estabelecimento só, lido como um setor.${respostas}`
                          : lida
                            ? `será lido separadamente.${respostas}`
                            : `abaixo de ${minimo} pessoas, o piso de anonimato, não será lido separadamente. Una-o a outro grupo.`}
                    </li>
                  );
                })}
              </ul>
              {excedentes.length > 0 && (
                <p className="mt-3 rounded border border-red-900 bg-red-950/60 p-2 text-xs text-red-100">
                  {excedentes.length} estabelecimento(s) com mais pessoas nas funções
                  do que o efetivo cadastrado ({excedentes.slice(0, 3).map((e) => e.name).join(", ")}
                  {excedentes.length > 3 ? " …" : ""}). Corrija o número ou o efetivo
                  do estabelecimento antes de salvar.
                </p>
              )}
              {equipesPequenas.length > 0 && (
                <p className="mt-3 rounded border border-amber-900 bg-amber-950/40 p-2 text-xs text-amber-100">
                  Em {equipesPequenas.length} estabelecimento(s), separar a liderança
                  deixa a equipe com menos de {PISO_RECORTE} pessoas (
                  {equipesPequenas.slice(0, 3).map((e) => `${e.name}: ${e.equipe}`).join(", ")}
                  {equipesPequenas.length > 3 ? " …" : ""}). Ali a equipe deixa de ter
                  retrato próprio. Se o trabalho for parecido, cadastre as equipes
                  dessas lojas como um setor por região, ou leia a equipe também
                  por função.
                </p>
              )}
              <div className="mt-4 flex flex-wrap items-center gap-3">
                <button
                  type="button"
                  disabled={!alteradas.size || salvando || excedentes.length > 0}
                  onClick={() => void salvar()}
                  className="rounded-lg bg-amber-500 px-5 py-2 text-sm font-black text-amber-950 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  {salvando ? "Salvando…" : "Salvar funções"}
                </button>
                {alteradas.size > 0 && !salvando && (
                  <span className="text-xs text-amber-200">Há alterações não salvas.</span>
                )}
                {aviso && <span className="text-xs text-emerald-300">{aviso}</span>}
              </div>
            </div>
          )}
        </>
      )}

      {erro && (
        <p className="rounded border border-red-900 bg-red-950 p-3 text-sm text-red-100">{erro}</p>
      )}
    </div>
  );
};
