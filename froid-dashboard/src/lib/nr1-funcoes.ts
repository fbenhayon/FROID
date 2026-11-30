/**
 * Funções de liderança (Leitura de Governança): as contas da etapa do cadastro.
 *
 * Ficam fora do componente para poderem ser testadas sem tela. Nenhum limite
 * é escrito aqui: o mínimo de pessoas por função vem do servidor
 * (leitura_governanca.py), e o piso de anonimato do recorte vem de
 * nr1-representatividade.
 */

export type EnderecoDaFuncao = {
  unit_id: string;
  name: string;
  external_code?: string;
  headcount: number;
};

export type FuncaoDeLideranca = { unit_id: string; name: string };

/** funcao -> estabelecimento -> pessoas */
export type MatrizDeFuncoes = Record<string, Record<string, number>>;

const normalizar = (texto: string) => texto.trim().toLowerCase();

/** Lê "estabelecimento;função;pessoas", uma linha por célula.
 *
 *  Aceita `;`, `,` e tabulação, porque a lista vem copiada de planilha. O
 *  estabelecimento casa pelo nome ou pelo código interno; a função, pelo nome.
 *  Linha que não casa não é descartada em silêncio: volta em `naoEncontradas`,
 *  para a tela dizer qual foi — preencher outra célula no lugar seria pior. */
export function interpretarListaDeFuncoes(
  texto: string,
  enderecos: EnderecoDaFuncao[],
  funcoes: FuncaoDeLideranca[],
): { celulas: Array<{ funcao: string; endereco: string; pessoas: number }>; naoEncontradas: string[] } {
  const celulas: Array<{ funcao: string; endereco: string; pessoas: number }> = [];
  const naoEncontradas: string[] = [];
  for (const bruta of texto.split(/\r?\n/)) {
    const linha = bruta.trim();
    if (!linha) continue;
    const partes = linha.split(/[;\t,]/).map((parte) => parte.trim());
    const [nomeEndereco = "", nomeFuncao = "", textoPessoas = ""] = partes;
    const endereco = enderecos.find(
      (e) =>
        normalizar(e.name) === normalizar(nomeEndereco) ||
        (e.external_code || "") !== "" && normalizar(e.external_code || "") === normalizar(nomeEndereco),
    );
    const funcao = funcoes.find((f) => normalizar(f.name) === normalizar(nomeFuncao));
    const pessoas = Number(textoPessoas.replace(/\./g, ""));
    if (!endereco || !funcao || !Number.isInteger(pessoas) || pessoas < 0) {
      naoEncontradas.push(linha);
      continue;
    }
    celulas.push({ funcao: funcao.unit_id, endereco: endereco.unit_id, pessoas });
  }
  return { celulas, naoEncontradas };
}

/** Pessoas e estabelecimentos de uma função, como a matriz está agora. */
export function totaisDaFuncao(matriz: MatrizDeFuncoes, funcao: string) {
  const celulas = Object.values(matriz[funcao] || {}).filter((n) => n > 0);
  return {
    pessoas: celulas.reduce((total, n) => total + n, 0),
    estabelecimentos: celulas.length,
  };
}

/** O que separar a liderança faz com a equipe de cada estabelecimento.
 *
 *  `excede`: mais pessoas nas funções do que o efetivo do endereço — dado
 *  errado em algum lugar, e a tela não deixa passar calado.
 *  `equipePequena`: o que sobra para a equipe fica abaixo do piso de recorte,
 *  e o setor daquele endereço deixa de ter retrato próprio. Avisar no cadastro
 *  é a única hora em que ainda dá para redesenhar a estrutura. */
export function impactoNasEquipes(
  enderecos: EnderecoDaFuncao[],
  matriz: MatrizDeFuncoes,
  pisoDoRecorte: number,
) {
  return enderecos.map((endereco) => {
    const lideranca = Object.values(matriz).reduce(
      (total, colunas) => total + (colunas[endereco.unit_id] || 0),
      0,
    );
    const equipe = endereco.headcount - lideranca;
    return {
      unit_id: endereco.unit_id,
      name: endereco.name,
      efetivo: endereco.headcount,
      lideranca,
      equipe,
      excede: lideranca > endereco.headcount,
      equipePequena: lideranca > 0 && equipe > 0 && equipe < pisoDoRecorte,
    };
  });
}
