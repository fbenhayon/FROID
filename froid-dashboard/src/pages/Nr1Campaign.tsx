import React, { useCallback, useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";

import type { FroidUser } from "../App";
import { EtapaNr1 } from "../components/nr1/EtapaNr1";
import { apiUrl } from "../lib/api";
import {
  caminhoDoPorte,
  exigeCenso,
  exigidoNaCampanha,
  exigidoNoRecorte,
  PISO_CAMPANHA,
  PISO_RECORTE,
} from "../lib/nr1-representatividade";
import { GlossarioDeSiglas, Sigla } from "../lib/siglas";
import { Nr1ExplicaPainel } from "../components/nr1/Nr1ExplicaPainel";

/**
 * Campanha e convites: a camada que faltava entre a estrutura da empresa e o
 * painel de conformidade.
 *
 * Os tres endpoints usados aqui existem no servidor desde a migration 010 —
 * criar campanha, abrir a coleta e gerar convites — e nenhuma tela os chamava.
 * Na pratica a coleta so comecava com alguem operando o banco a mao, e era por
 * isso que a configuracao precisava ser "conduzida pela equipe FROID".
 *
 * Duas propriedades desta tela nao sao estilo, sao consequencia da norma:
 *
 * - O efetivo do periodo de referencia aparece com o numero de respostas que
 *   ele exige, na hora em que e digitado. Descobrir no fim da coleta que
 *   faltavam 40 respostas e a conversa que o portao de representatividade
 *   existe para evitar, nao para produzir.
 * - Os tokens dos convites sao mostrados UMA vez. O servidor guarda o digest,
 *   nunca o token, e nao guarda o par matricula-token em lugar nenhum — e essa
 *   ausencia que sustenta o anonimato. Perder esta tela sem baixar o arquivo
 *   significa reemitir os convites, nao recupera-los.
 */

const CONTATO = "froid@froid.com.br";

/** O estado da campanha em portugues.
 *
 *  O enum do banco vazava cru para a tela — DRAFT, OPEN, CLOSED — numa pagina
 *  que a empresa contratante abre na frente da diretoria dela. "OPEN" ainda se
 *  adivinha; "DRAFT" ao lado de uma campanha que ja custou dinheiro, nao. */
const ESTADO_DA_CAMPANHA: Record<string, string> = {
  draft: "Rascunho",
  open: "Em coleta",
  closed: "Encerrada",
  cancelled: "Cancelada",
};

type Unidade = {
  unit_id: string;
  parent_unit_id: string | null;
  unit_type: "site" | "sector" | "exposure_group";
  name: string;
  external_code: string;
  headcount: number;
  status: string;
  child_count: number;
};

type Instrumento = {
  instrument_id: string;
  code: string;
  version: string;
  title: string;
  language: string;
  scale_min: number;
  scale_max: number;
  source_reference: string;
};

type Campanha = {
  campaign_id: string;
  title: string;
  status: string;
  opens_at?: string;
  closes_at?: string;
  unit_id?: string | null;
  unit_name?: string | null;
  reference_period?: string;
  created_at?: string;
  target_headcount?: number;
  /** Convites ja emitidos, ou ausente quando o papel nao pode conta-los.
   *
   *  Ausente NAO e zero. A politica de RLS da tabela de convites nomeia owner,
   *  administrator e compliance_manager; `occupational_health` tambem lista
   *  campanhas e nao enxerga convite nenhum. Se o servidor devolvesse 0 nesse
   *  caso, a tela afirmaria "nenhum convite emitido" sobre uma campanha em
   *  plena coleta. O servidor devolve nulo e esta tela nao escreve nada. */
  invitations?: number | null;
};

/** Data e hora curtas, ou vazio quando o valor nao e uma data. */
function dataCurta(iso?: string): string {
  if (!iso) return "";
  const data = new Date(iso);
  return Number.isNaN(data.getTime()) ? "" : data.toLocaleDateString("pt-BR");
}

function dataHoraCurta(iso?: string): string {
  if (!iso) return "";
  const data = new Date(iso);
  return Number.isNaN(data.getTime())
    ? ""
    : data.toLocaleString("pt-BR", { dateStyle: "short", timeStyle: "short" });
}

/** O que distingue esta campanha de outra com o MESMO titulo.
 *
 *  A lista mostrava titulo e estado, e nada mais. Em 09/09/2026 um operador
 *  criou quatro campanhas — dois pares de titulos identicos — e emitiu os
 *  convites na errada. Nao havia como ele acertar: as duas linhas eram
 *  identicas na tela, e campanha nao aceita edicao nem renomeacao.
 *
 *  Cada parte so entra quando existe. Escrever "periodo —" ou "0 trabalhadores"
 *  para um campo ausente seria inventar o que nao foi apurado, e num painel de
 *  conformidade o campo vazio inventado e indistinguivel do declarado. */
function identificacaoDaCampanha(campanha: Campanha): string {
  const partes: string[] = [];
  if (campanha.reference_period) {
    partes.push(`período ${campanha.reference_period}`);
  }
  partes.push(campanha.unit_name || "organização inteira");
  if (campanha.target_headcount) {
    partes.push(`${campanha.target_headcount} trabalhadores`);
  }
  const abre = dataCurta(campanha.opens_at);
  const fecha = dataCurta(campanha.closes_at);
  if (abre && fecha) partes.push(`coleta ${abre} a ${fecha}`);
  const criada = dataHoraCurta(campanha.created_at);
  if (criada) partes.push(`criada ${criada}`);
  return partes.join(" · ");
}

type Convite = { payroll_number: string; token: string };

type Props = { user: FroidUser | null };

function token() {
  return localStorage.getItem("froid_token") || "";
}

/** A base publica do link que o trabalhador abre.
 *
 *  `/avaliacao` e rota direta: `normalizarEntradaDireta` (lib/entrada-direta)
 *  a reescreve para `/app/#/avaliacao` preservando a query, justamente para
 *  que o token sobreviva — e roda ANTES de o React montar, senao o roteador
 *  chega primeiro e manda o trabalhador para o login. Distribuir o link com hash funcionaria, mas passa por filtro de
 *  e-mail corporativo bem pior — e sao centenas de caixas de entrada. */
export function linkDoConvite(t: string): string {
  const origem =
    typeof window !== "undefined" && window.location.origin
      ? window.location.origin
      : "https://www.froid.com.br";
  return `${origem}/avaliacao?token=${encodeURIComponent(t)}`;
}

async function chamar(caminho: string, organizationId: string, init?: RequestInit) {
  const resposta = await fetch(apiUrl(caminho), {
    ...init,
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${token()}`,
      "X-FROID-Organization-ID": organizationId,
      ...(init?.headers || {}),
    },
  });
  const texto = await resposta.text();
  const corpo = texto ? JSON.parse(texto) : {};
  if (!resposta.ok) throw new Error(corpo?.detail || `falha ${resposta.status}`);
  return corpo;
}

const Campo: React.FC<{
  rotulo: string;
  valor: string;
  onChange: (v: string) => void;
  obrigatorio?: boolean;
  placeholder?: string;
  tipo?: string;
  dica?: string;
}> = ({ rotulo, valor, onChange, obrigatorio, placeholder, tipo = "text", dica }) => (
  <label className="block">
    <span className="text-xs font-black text-slate-300">
      {rotulo}
      {obrigatorio && <span className="ml-1 text-red-300">*</span>}
    </span>
    {/* Placeholder em italico e apagado, e nao no mesmo tom do texto digitado.
        Duas vezes no mesmo teste alguem leu exemplo como conteudo: uma no
        aviso de finalidade, que foi gravado VAZIO numa campanha que nao aceita
        edicao, e outra na reemissao, onde as matriculas de exemplo foram
        tomadas por uma lista de quem faltava responder. Campo que parece
        preenchido e o mesmo defeito da hora em branco no seletor de data. */}
    <input
      type={tipo}
      value={valor}
      placeholder={placeholder}
      onChange={(e) => onChange(e.target.value)}
      className="mt-1 w-full rounded-md border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100 outline-none placeholder:italic placeholder:text-slate-600 focus:border-cyan-500"
    />
    {dica && <span className="mt-1 block text-[11px] leading-4 text-slate-500">{dica}</span>}
  </label>
);

/**
 * Uma linha da lista colada pelo RH.
 *
 * Aceita `matricula`, `matricula;setor` e `matricula,setor` porque a lista vem
 * de uma planilha e ninguem vai reformatar centenas de linhas a mao. O setor e
 * casado pelo NOME ou pelo CODIGO INTERNO da unidade, sem diferenciar
 * maiuscula — o RH conhece a unidade pelo nome que usa, nao pelo UUID.
 */
export function interpretarLinha(
  linha: string,
  unidades: Unidade[],
): { payroll_number: string; unit_id: string | null; setorNaoEncontrado: string } | null {
  const limpa = linha.trim();
  if (!limpa) return null;
  const partes = limpa.split(/[;,\t]/).map((parte) => parte.trim());
  const matricula = partes[0] || "";
  if (!matricula) return null;
  const setor = partes[1] || "";
  if (!setor) return { payroll_number: matricula, unit_id: null, setorNaoEncontrado: "" };
  const alvo = setor.toLowerCase();
  const achada = unidades.find(
    (unidade) =>
      unidade.name.trim().toLowerCase() === alvo ||
      (unidade.external_code || "").trim().toLowerCase() === alvo,
  );
  return {
    payroll_number: matricula,
    unit_id: achada ? achada.unit_id : null,
    setorNaoEncontrado: achada ? "" : setor,
  };
}

/** O CSV que o RH abre no Excel para disparar os convites.
 *
 *  Ponto e virgula como separador, e BOM na frente: o Excel em portugues do
 *  Brasil abre CSV virgulado numa coluna so e come o acento sem o BOM. A
 *  planilha chegaria ilegivel justamente a quem precisa usa-la sob pressa. */
export function montarCsv(convites: Convite[]): string {
  const linhas = ["matricula;link"];
  for (const convite of convites) {
    linhas.push(`${convite.payroll_number};${linkDoConvite(convite.token)}`);
  }
  return `﻿${linhas.join("\r\n")}\r\n`;
}

/**
 * `datetime-local` exige 'AAAA-MM-DDTHH:mm' em hora LOCAL.
 *
 * `toISOString()` devolveria UTC e adiantaria a janela em três horas no
 * Brasil — a coleta abriria antes do horário que a tela mostra.
 */
function paraCampoLocal(data: Date): string {
  const doisDigitos = (n: number) => String(n).padStart(2, "0");
  return (
    `${data.getFullYear()}-${doisDigitos(data.getMonth() + 1)}-` +
    `${doisDigitos(data.getDate())}T${doisDigitos(data.getHours())}:` +
    `${doisDigitos(data.getMinutes())}`
  );
}

/**
 * Janela sugerida: começa hoje às 8h, fecha em duas semanas às 18h.
 *
 * Não é conveniência. O seletor de data do navegador deixa a HORA em branco
 * quando a pessoa escolhe só o dia, e um `datetime-local` sem hora vale string
 * VAZIA — a tela mostra "29/08/2026 --:--" e o campo, para o código, está em
 * branco. Quem preencheu tudo o que via recebia "a janela de coleta é
 * obrigatória" sem nada para corrigir. Nascer preenchido elimina o estado em
 * que o campo parece cheio e está vazio.
 */
function janelaPadrao(): { abre: string; fecha: string } {
  const abre = new Date();
  abre.setHours(8, 0, 0, 0);
  const fecha = new Date(abre);
  fecha.setDate(fecha.getDate() + 14);
  fecha.setHours(18, 0, 0, 0);
  return { abre: paraCampoLocal(abre), fecha: paraCampoLocal(fecha) };
}

export const Nr1Campaign: React.FC<Props> = ({ user }) => {
  const organizationId = String(user?.active_organization_id || "");

  const [erro, setErro] = useState("");
  const [aviso, setAviso] = useState("");
  const [salvando, setSalvando] = useState(false);

  const [unidades, setUnidades] = useState<Unidade[]>([]);
  const [instrumentos, setInstrumentos] = useState<Instrumento[]>([]);
  // Se cada lista foi LIDA. Lista vazia porque a leitura falhou não é lista
  // vazia: até 01/12/2026 uma recusa de permissão na leitura das campanhas
  // derrubava as três leituras juntas, e a tela afirmava "Nenhum
  // estabelecimento cadastrado" e "Nenhum publicado" a uma empresa com 40
  // estabelecimentos e o instrumento publicado.
  const [unidadesLidas, setUnidadesLidas] = useState(false);
  const [instrumentosLidos, setInstrumentosLidos] = useState(false);
  const [campanhas, setCampanhas] = useState<Campanha[]>([]);
  const [selecionada, setSelecionada] = useState<Campanha | null>(null);
  // A ultima campanha criada nesta visita. Existe para que a confirmacao
  // apareca AO LADO do botao que a produziu — ver o comentario em `criar`.
  const [ultimaCriada, setUltimaCriada] = useState<Campanha | null>(null);
  // Emitir convite em rascunho produz link que nao abre. E um fluxo legitimo
  // (preparar antes, abrir no dia), entao a tela avisa e pede ciencia em vez
  // de proibir — mas nao deixa acontecer por distracao.
  const [cienteRascunho, setCienteRascunho] = useState(false);

  const [instrumentoId, setInstrumentoId] = useState("");
  const [titulo, setTitulo] = useState("");
  const [unidadeId, setUnidadeId] = useState("");
  const [periodo, setPeriodo] = useState("");
  const [efetivo, setEfetivo] = useState("");
  const [janela] = useState(janelaPadrao);
  const [abreEm, setAbreEm] = useState(janela.abre);
  const [fechaEm, setFechaEm] = useState(janela.fecha);
  const [finalidade, setFinalidade] = useState("");
  const [canalRotulo, setCanalRotulo] = useState("");
  const [canalDetalhe, setCanalDetalhe] = useState("");

  const [lista, setLista] = useState("");
  const [convites, setConvites] = useState<Convite[]>([]);
  // Matriculas que o servidor ignorou por ja terem convite nesta campanha.
  const [jaConvidados, setJaConvidados] = useState<string[]>([]);
  // Encerrar nao tem volta, entao pede um segundo clique deliberado.
  const [confirmandoFecho, setConfirmandoFecho] = useState<string | null>(null);
  // Cancelar tambem nao tem volta. E barato — o rascunho esta vazio —, mas o
  // que se perde e o titulo: nao ha renomear nem reabrir.
  const [confirmandoCancelamento, setConfirmandoCancelamento] = useState<
    string | null
  >(null);
  const [listaReemissao, setListaReemissao] = useState("");
  const [semConvitePendente, setSemConvitePendente] = useState<string[]>([]);

  const carregar = useCallback(async () => {
    if (!organizationId) return;
    setErro("");
    // Cada leitura por si: a falha de uma não apaga as outras, e a mensagem
    // que aparece é a da recusa — não a ausência que ela fabricaria.
    const [u, i, c] = await Promise.allSettled([
      chamar(`/api/organizations/${organizationId}/nr1/units`, organizationId),
      chamar(`/api/organizations/${organizationId}/nr1/instruments`, organizationId),
      chamar(`/api/organizations/${organizationId}/nr1/campaigns`, organizationId),
    ]);
    const falhas: string[] = [];
    if (u.status === "fulfilled") {
      setUnidades(u.value.units || []);
      setUnidadesLidas(true);
    } else {
      setUnidadesLidas(false);
      falhas.push(String((u.reason as Error).message));
    }
    if (i.status === "fulfilled") {
      const publicados: Instrumento[] = i.value.instruments || [];
      setInstrumentos(publicados);
      setInstrumentosLidos(true);
      setInstrumentoId((atual) => atual || publicados[0]?.instrument_id || "");
    } else {
      setInstrumentosLidos(false);
      falhas.push(String((i.reason as Error).message));
    }
    if (c.status === "fulfilled") {
      setCampanhas(c.value.campaigns || []);
    } else {
      falhas.push(String((c.reason as Error).message));
    }
    if (falhas.length) setErro(Array.from(new Set(falhas)).join(" · "));
  }, [organizationId]);

  useEffect(() => {
    void carregar();
  }, [carregar]);

  // Trocar de campanha zera a ciencia. Sem isso, marcar "emitir mesmo assim"
  // numa campanha valeria para a proxima que fosse selecionada — que e
  // exatamente o engano que a caixa existe para impedir.
  useEffect(() => {
    setCienteRascunho(false);
  }, [selecionada?.campaign_id]);

  const estabelecimentos = useMemo(
    () => unidades.filter((u) => u.unit_type === "site"),
    [unidades],
  );
  const setores = useMemo(
    () => unidades.filter((u) => u.unit_type === "sector"),
    [unidades],
  );
  const efetivoTotal = useMemo(
    () => estabelecimentos.reduce((soma, site) => soma + site.headcount, 0),
    [estabelecimentos],
  );

  // O efetivo digitado manda, porque e ele que vai para o banco e decide o
  // portao. O somado da estrutura entra so como sugestao — divergir dele e
  // legitimo (rotatividade, periodo de referencia diferente do cadastro).
  const efetivoNumero = Number(efetivo) || 0;
  const exigidoAgora = exigidoNaCampanha(efetivoNumero);
  const caminho = caminhoDoPorte(efetivoNumero || efetivoTotal);

  const criar = async () => {
    setErro("");
    setAviso("");
    // Um erro por campo, nomeando o campo. A mensagem única ("instrumento,
    // título e janela são obrigatórios") era verdadeira e inútil: ela não diz
    // QUAL dos três, e no caso mais comum — hora em branco num campo que
    // mostra a data — o operador olha para um formulário que lhe parece
    // completo e não tem o que corrigir.
    if (!instrumentoId) {
      setErro(
        "Escolha o instrumento. Se a lista estiver vazia, nenhum questionário " +
          "está publicado no catálogo e a campanha não tem o que aplicar.",
      );
      return;
    }
    if (!titulo.trim()) {
      setErro("Dê um título à campanha: é por ele que ela aparece no painel.");
      return;
    }
    if (!abreEm || !fechaEm) {
      const faltando = !abreEm ? "Abertura da coleta" : "Fechamento da coleta";
      setErro(
        `O campo “${faltando}” precisa de data E hora. O seletor do navegador ` +
          "deixa a hora em branco (--:--) quando só o dia é escolhido, e sem a " +
          "hora o campo inteiro conta como vazio — clique sobre --:-- e informe " +
          "a hora.",
      );
      return;
    }
    if (new Date(fechaEm).getTime() <= new Date(abreEm).getTime()) {
      setErro("O fechamento precisa ser depois da abertura.");
      return;
    }
    if (efetivoNumero <= 0) {
      setErro(
        "Informe o efetivo do período de referência: sem denominador não há " +
          "amostra suficiente, e o servidor recusa abrir a coleta sem ele.",
      );
      return;
    }
    if (!canalRotulo.trim() || !canalDetalhe.trim()) {
      setErro(
        "O canal de apoio ao trabalhador é obrigatório. Perguntar a alguém " +
          "como ele está sem ter para onde encaminhá-lo é pior do que não perguntar.",
      );
      return;
    }
    // O periodo de referencia vai para o CABECALHO do inventario, e um
    // documento de conformidade que nao diz a que periodo se refere e a
    // primeira coisa que um auditor devolve. O servidor aceita vazio; a
    // campanha nao aceita edicao. Entao a hora de exigir e esta.
    if (!periodo.trim()) {
      setErro(
        "Informe o período de referência (por exemplo, 2026). Ele vai para o " +
          "cabeçalho do inventário, e a campanha não aceita edição depois de " +
          "criada.",
      );
      return;
    }
    // O servidor aceita finalidade vazia: ele anexa a base legal e a campanha
    // abre. O resultado e um aviso correto e mudo — o trabalhador le o artigo
    // da LGPD e nenhuma palavra da empresa dele. E campanha nao tem edicao:
    // gravada vazia, fica vazia para sempre. A trava e de tela porque a
    // exigencia e de qualidade do aviso, nao de validade juridica.
    if (!finalidade.trim()) {
      setErro(
        "Escreva o aviso de finalidade. Sem ele o trabalhador lê apenas a base " +
          "legal, sem uma palavra da empresa sobre por que está sendo " +
          "perguntado — e é esse texto que sustenta a adesão. A campanha não " +
          "aceita edição depois de criada.",
      );
      return;
    }
    setSalvando(true);
    try {
      const criada = await chamar(
        `/api/organizations/${organizationId}/nr1/campaigns`,
        organizationId,
        {
          method: "POST",
          body: JSON.stringify({
            instrument_id: instrumentoId,
            title: titulo.trim(),
            unit_id: unidadeId || null,
            reference_period: periodo.trim(),
            target_headcount: efetivoNumero,
            opens_at: new Date(abreEm).toISOString(),
            closes_at: new Date(fechaEm).toISOString(),
            purpose_notice: finalidade.trim(),
            support_channel_label: canalRotulo.trim(),
            support_channel_detail: canalDetalhe.trim(),
          }),
        },
      );
      const nova: Campanha = {
        campaign_id: String(criada.campaign_id),
        title: titulo.trim(),
        status: "draft",
        target_headcount: efetivoNumero,
        reference_period: periodo.trim(),
        unit_name: unidadeId
          ? estabelecimentos.find((site) => site.unit_id === unidadeId)?.name ||
            null
          : null,
        opens_at: new Date(abreEm).toISOString(),
        closes_at: new Date(fechaEm).toISOString(),
        created_at: new Date().toISOString(),
        invitations: 0,
      };
      setAviso(
        "Campanha criada em rascunho. Ela ainda não coleta nada: abrir a " +
          "coleta é um segundo ato, e é ele que começa a contar a janela.",
      );
      // Esse aviso aparece no TOPO da página, e o botão que o dispara está no
      // fim de um formulário longo: quem clica não vê o aviso — vê o mesmo
      // formulário, preenchido do jeito que estava. Em 09/09/2026 isso produziu
      // QUATRO campanhas onde deviam existir duas, em dois pares de títulos
      // idênticos: o operador clicou de novo porque nada na tela dizia que a
      // primeira tinha sido criada. Campanha não tem edição nem remoção, então
      // o clique repetido é permanente.
      //
      // Duas mudanças, e as duas são necessárias. A confirmação nasce ao lado
      // do botão, com o que identifica a campanha. E o título — o único campo
      // que a campanha seguinte precisa ter diferente — é esvaziado. Período,
      // efetivo, abrangência, finalidade e canal continuam preenchidos de
      // propósito: são propriedades da empresa e do ciclo, não desta campanha,
      // e limpá-los faria a segunda campanha legítima custar o formulário
      // inteiro de novo.
      setUltimaCriada(nova);
      setTitulo("");
      await carregar();
      setSelecionada(nova);
    } catch (e) {
      setErro(String((e as Error).message));
    } finally {
      setSalvando(false);
    }
  };

  const abrir = async (campanha: Campanha) => {
    setErro("");
    setAviso("");
    setSalvando(true);
    try {
      await chamar(
        `/api/organizations/${organizationId}/nr1/campaigns/${campanha.campaign_id}/open`,
        organizationId,
        { method: "POST" },
      );
      setAviso("Coleta aberta. Os convites já podem ser distribuídos.");
      await carregar();
      setSelecionada({ ...campanha, status: "open" });
    } catch (e) {
      setErro(String((e as Error).message));
    } finally {
      setSalvando(false);
    }
  };

  /** Encerra a coleta — e é o encerramento que torna o resultado legível.
   *
   *  Não é o único lugar: `Nr1Dashboard` já encerrava. Mas lá o botão só
   *  aparece depois de selecionar uma campanha, carregar o painel dela e cair
   *  no bloco de resultado suprimido — três passos, no fim de um caminho que
   *  quem está montando a campanha ainda não percorreu. Aqui está a tela do
   *  ciclo (criar → abrir → convidar), e faltava justamente como termina.
   *
   *  Encerrar é definitivo — não há rota que devolva uma campanha encerrada ao
   *  estado aberto —, e por isso a confirmação em dois passos. */
  const fechar = async (campanha: Campanha) => {
    setErro("");
    setAviso("");
    setSalvando(true);
    try {
      await chamar(
        `/api/organizations/${organizationId}/nr1/campaigns/${campanha.campaign_id}/close`,
        organizationId,
        { method: "POST" },
      );
      setConfirmandoFecho(null);
      setAviso(
        "Coleta encerrada. O resultado agregado passa a ser legível no painel " +
          "de conformidade, e o inventário já pode ser gerado.",
      );
      await carregar();
      setSelecionada({ ...campanha, status: "closed" });
    } catch (e) {
      setErro(String((e as Error).message));
    } finally {
      setSalvando(false);
    }
  };

  /** As que ainda estao em jogo. Cancelada nao some — sai da frente. */
  const campanhasVivas = useMemo(
    () => campanhas.filter((c) => c.status !== "cancelled"),
    [campanhas],
  );
  const canceladas = useMemo(
    () => campanhas.filter((c) => c.status === "cancelled"),
    [campanhas],
  );

  /** Campanha ja existente com o titulo que esta sendo digitado. */
  const tituloJaExiste = useMemo(() => {
    const alvo = titulo.trim().toLowerCase();
    if (!alvo) return null;
    return (
      campanhasVivas.find((c) => c.title.trim().toLowerCase() === alvo) || null
    );
  }, [campanhasVivas, titulo]);

  /** Ha mais de uma campanha com o mesmo titulo na lista. */
  const haHomonimas = useMemo(() => {
    const vistos = new Set<string>();
    for (const campanha of campanhasVivas) {
      const chave = campanha.title.trim().toLowerCase();
      if (vistos.has(chave)) return true;
      vistos.add(chave);
    }
    return false;
  }, [campanhasVivas]);

  /** Campanhas em coleta ao mesmo tempo — cada uma com o proprio portao. */
  const emColeta = useMemo(
    () => campanhasVivas.filter((c) => c.status === "open"),
    [campanhasVivas],
  );

  /** Tira da lista um rascunho que nunca chegou a existir de verdade.
   *
   *  Cancelar NAO e excluir: a linha continua no banco e o FROID Explica
   *  continua certo ao dizer que campanha nao se exclui — o inventario tem
   *  guarda de vinte anos. O que o servidor aceita cancelar e so o rascunho
   *  sem convite nenhum: esse nao sustenta inventario, nao tem resposta e nao
   *  tem link distribuido. Os dois portoes ficam no SQL. */
  const cancelar = async (campanha: Campanha) => {
    setErro("");
    setAviso("");
    setSalvando(true);
    try {
      await chamar(
        `/api/organizations/${organizationId}/nr1/campaigns/${campanha.campaign_id}/cancel`,
        organizationId,
        { method: "POST" },
      );
      setConfirmandoCancelamento(null);
      setAviso(
        `Campanha “${campanha.title}” cancelada. Ela sai da lista de trabalho ` +
          "e continua registrada — cancelar não apaga nada.",
      );
      if (selecionada?.campaign_id === campanha.campaign_id) setSelecionada(null);
      if (ultimaCriada?.campaign_id === campanha.campaign_id) setUltimaCriada(null);
      await carregar();
    } catch (e) {
      setErro(String((e as Error).message));
    } finally {
      setSalvando(false);
    }
  };

  const linhasInterpretadas = useMemo(
    () =>
      lista
        .split(/\r?\n/)
        .map((linha) => interpretarLinha(linha, unidades))
        .filter(Boolean) as Array<{
        payroll_number: string;
        unit_id: string | null;
        setorNaoEncontrado: string;
      }>,
    [lista, unidades],
  );

  const setoresNaoEncontrados = useMemo(
    () =>
      Array.from(
        new Set(
          linhasInterpretadas.map((linha) => linha.setorNaoEncontrado).filter(Boolean),
        ),
      ),
    [linhasInterpretadas],
  );

  const duplicadas = useMemo(() => {
    const vistas = new Set<string>();
    const repetidas = new Set<string>();
    for (const linha of linhasInterpretadas) {
      const chave = linha.payroll_number.toLowerCase();
      if (vistas.has(chave)) repetidas.add(linha.payroll_number);
      vistas.add(chave);
    }
    return Array.from(repetidas);
  }, [linhasInterpretadas]);

  /** Como a lista colada se distribui pelos setores.
   *
   *  Existe para que o aviso aconteca ANTES da emissao. O setor vai gravado no
   *  convite; depois de emitido, corrigir exige campanha nova. */
  const porSetor = useMemo(() => {
    const contagem = new Map<string, number>();
    for (const linha of linhasInterpretadas) {
      if (!linha.unit_id) continue;
      contagem.set(linha.unit_id, (contagem.get(linha.unit_id) || 0) + 1);
    }
    return Array.from(contagem.entries())
      .map(([unitId, pessoas]) => ({
        unitId,
        pessoas,
        // Todas as unidades, e não só os setores: a linha colada também pode
        // apontar um grupo por função (Leitura de Governança, "Gerentes de
        // loja"), e o operador precisa ver o nome dele, não um identificador.
        nome: unidades.find((u) => u.unit_id === unitId)?.name || unitId,
      }))
      .sort((a, b) => a.pessoas - b.pessoas);
  }, [linhasInterpretadas, unidades]);

  const setoresAbaixoDoPiso = useMemo(
    () => porSetor.filter((s) => s.pessoas < PISO_RECORTE),
    [porSetor],
  );

  /** Matricula sem setor declarado. Conta para a campanha e nao forma recorte —
   *  o que e diferente de setor digitado errado, que e engano. */
  const semSetor = useMemo(
    () =>
      linhasInterpretadas.filter((l) => !l.unit_id && !l.setorNaoEncontrado)
        .length,
    [linhasInterpretadas],
  );

  /** Campanha em que convite emitido nunca vai funcionar.
   *
   *  Encerrada e cancelada nao voltam: `nr1_open_campaign` so aceita campanha
   *  em rascunho, e nao existe outra rota que mude o estado de volta. O link
   *  emitido aqui nasceria morto — e os links sao mostrados UMA vez, entao
   *  quem emitisse no estado errado nem teria como conferir depois o que
   *  distribuiu. Rascunho NAO entra nesta lista: ali o link revive quando a
   *  coleta abre, e preparar antes e um fluxo legitimo. */
  const emissaoImpossivel =
    selecionada?.status === "closed" || selecionada?.status === "cancelled";

  /** Respostas que a campanha selecionada precisa somar para publicar. */
  const exigidoNaSelecionada = useMemo(
    () => exigidoNaCampanha(Number(selecionada?.target_headcount) || 0),
    [selecionada],
  );

  /** Convites que a campanha ja tinha, ou null quando o servidor nao contou.
   *
   *  Null e diferente de zero e a diferenca muda a conta: com null, o maximo
   *  alcancavel considera apenas esta emissao, e o aviso diz isso em vez de
   *  afirmar um total que ninguem apurou. */
  const convitesJaEmitidos =
    typeof selecionada?.invitations === "number" ? selecionada.invitations : null;

  /** Teto de respostas que esta campanha ainda pode alcancar.
   *
   *  E um TETO, e generoso: supoe adesao de 100% e nao desconta matriculas
   *  desta lista que ja tenham convite (o servidor as ignora). Se nem o teto
   *  vence o portao, nenhuma adesao vence — que e exatamente o caso em que
   *  vale avisar. */
  const alcanceMaximo =
    (convitesJaEmitidos || 0) + linhasInterpretadas.length;

  const alcanceInsuficiente =
    !!selecionada &&
    exigidoNaSelecionada !== null &&
    linhasInterpretadas.length > 0 &&
    alcanceMaximo < exigidoNaSelecionada;

  const gerarConvites = async () => {
    setErro("");
    setAviso("");
    if (!selecionada) return;
    if (emissaoImpossivel) {
      setErro(
        `A campanha “${selecionada.title}” está ` +
          `${(ESTADO_DA_CAMPANHA[selecionada.status] || selecionada.status).toLowerCase()}` +
          " e não volta a coletar — convite emitido nela nunca abriria. " +
          "Selecione a campanha em coleta na seção 2, ou crie uma nova.",
      );
      return;
    }
    if (selecionada.status === "draft" && !cienteRascunho) {
      setErro(
        "Esta campanha ainda está em rascunho: o link emitido agora mostra " +
          "“convite indisponível” até a coleta abrir. Marque a ciência acima " +
          "para emitir mesmo assim, ou abra a coleta antes na seção 2.",
      );
      return;
    }
    if (!linhasInterpretadas.length) {
      setErro("Cole a lista de matrículas primeiro.");
      return;
    }
    if (duplicadas.length) {
      setErro(
        `Matrícula repetida na lista: ${duplicadas.slice(0, 5).join(", ")}. ` +
          "Cada pessoa recebe um convite; repetir gera dois links para a mesma " +
          "pessoa e infla o denominador da adesão.",
      );
      return;
    }
    setSalvando(true);
    try {
      const resposta = await chamar(
        `/api/organizations/${organizationId}/nr1/campaigns/${selecionada.campaign_id}/invitations`,
        organizationId,
        {
          method: "POST",
          body: JSON.stringify({
            subjects: linhasInterpretadas.map((linha) => ({
              payroll_number: linha.payroll_number,
              unit_id: linha.unit_id,
            })),
          }),
        },
      );
      setConvites(resposta.links || []);
      setJaConvidados(resposta.already_invited || []);
      setAviso(
        `${resposta.created} convite(s) emitido(s). Baixe o arquivo agora: ` +
          "os links não são recuperáveis depois que esta tela sair.",
      );
    } catch (e) {
      setErro(String((e as Error).message));
    } finally {
      setSalvando(false);
    }
  };

  /** Troca o link de quem perdeu o dele. Destrutivo por natureza: o link
   *  anterior morre. Por isso e acao separada, com lista propria — nao um
   *  segundo clique no mesmo botao de emitir. */
  const reemitir = async () => {
    setErro("");
    setAviso("");
    if (!selecionada) return;
    const matriculas = listaReemissao
      .split(/\r?\n/)
      // Aceita a linha inteira colada da planilha: só a matrícula importa aqui,
      // porque a reemissão preserva o setor gravado na emissão original.
      .map((linha) => linha.split(/[;,\t]/)[0].trim())
      .filter(Boolean);
    if (!matriculas.length) {
      setErro("Cole as matrículas que precisam de link novo.");
      return;
    }
    setSalvando(true);
    try {
      const resposta = await chamar(
        `/api/organizations/${organizationId}/nr1/campaigns/${selecionada.campaign_id}/invitations/reissue`,
        organizationId,
        { method: "POST", body: JSON.stringify({ payroll_numbers: matriculas }) },
      );
      setConvites(resposta.links || []);
      setJaConvidados([]);
      setSemConvitePendente(resposta.sem_convite_pendente || []);
      setAviso(
        `${resposta.reissued} convite(s) reemitido(s). O link anterior dessas ` +
          "pessoas parou de funcionar agora — baixe o arquivo e distribua.",
      );
    } catch (e) {
      setErro(String((e as Error).message));
    } finally {
      setSalvando(false);
    }
  };

  const baixarCsv = () => {
    const blob = new Blob([montarCsv(convites)], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const ancora = document.createElement("a");
    ancora.href = url;
    // O aviso vai no NOME do arquivo, nao dentro dele: dentro quebraria a
    // planilha, e no nome ele sobrevive ao download, ao anexo de e-mail e a
    // pasta compartilhada onde o arquivo costuma ficar esquecido.
    ancora.download = `convites-${(selecionada?.title || "campanha")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-|-$/g, "")}-APAGAR-APOS-DISTRIBUIR.csv`;
    document.body.appendChild(ancora);
    ancora.click();
    document.body.removeChild(ancora);
    URL.revokeObjectURL(url);
  };

  // Sair da tela com convites na mao e perde-los de vez. O aviso do navegador e
  // grosseiro, e e proporcional: reemitir invalida os ja distribuidos e
  // recomeca a distribuicao do zero.
  useEffect(() => {
    if (!convites.length) return undefined;
    const avisar = (evento: BeforeUnloadEvent) => {
      evento.preventDefault();
      evento.returnValue = "";
    };
    window.addEventListener("beforeunload", avisar);
    return () => window.removeEventListener("beforeunload", avisar);
  }, [convites.length]);

  if (!organizationId) {
    return (
      <div className="min-h-screen bg-slate-950 p-8 text-slate-100">
        <p className="text-sm text-slate-300">
          Nenhuma organização ativa nesta sessão. Recarregue a página; se
          persistir, escreva para{" "}
          <a className="underline" href={`mailto:${CONTATO}`}>
            {CONTATO}
          </a>
          .
        </p>
      </div>
    );
  }

  return (
    <div className="min-h-screen bg-slate-950 px-4 py-6 text-slate-100">
      <div className="mx-auto grid w-full max-w-[104rem] items-start gap-4 px-3 xl:grid-cols-[minmax(0,1fr)_400px]">
      <main className="w-full min-w-0 ">
        <header className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <EtapaNr1 user={user} etapa="NR-1 · Coleta" />
            <h1 className="mt-2 text-2xl font-black text-white">Campanha e convites</h1>
            <p className="mt-2 max-w-2xl text-sm leading-6 text-slate-400">
              A campanha define a janela e o denominador; o convite é o link
              único que cada pessoa recebe. O FROID guarda o resumo
              criptográfico do link e um pseudônimo da matrícula — nunca o par
              entre os dois, que é o que impede reconstruir quem respondeu o quê.
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <Link
              to="/access/empresa?voltar=campanha"
              className="rounded border border-slate-700 px-4 py-2 text-xs font-black text-slate-200 hover:bg-slate-900"
            >
              Estrutura da empresa
            </Link>
            {/* A sequencia inteira, e o que nao tem volta. */}
            <div className="flex items-center border-l border-slate-800 pl-3">
              <Link
                to="/nr1/explica?verbete=ordem-dos-atos"
                title="Perguntas sobre a norma, sobre a metodologia e sobre como ler o resultado — com a fonte normativa."
                className="rounded border border-cyan-700 bg-cyan-950 px-4 py-2 text-xs font-black text-cyan-100 hover:bg-cyan-900"
              >
                FROID Explica NR-1
              </Link>
            </div>
            <Link
              to="/nr1"
              className="rounded border border-cyan-700 bg-cyan-950 px-4 py-2 text-xs font-black text-cyan-100 hover:bg-cyan-900"
            >
              Painel de conformidade
            </Link>
          </div>
        </header>

        {erro && (
          <p className="mt-4 rounded border border-red-900 bg-red-950 p-3 text-xs font-bold text-red-200">
            {erro}
          </p>
        )}
        {aviso && (
          <p className="mt-4 rounded border border-emerald-900 bg-emerald-950 p-3 text-xs font-bold text-emerald-200">
            {aviso}
          </p>
        )}

        {unidadesLidas && !estabelecimentos.length && (
          <p className="mt-4 rounded border border-amber-800 bg-amber-950/60 p-3 text-xs leading-5 text-amber-100">
            Nenhum estabelecimento cadastrado. A campanha pode ser criada assim
            mesmo, mas sem unidades os convites não têm setor e nenhum recorte
            existe para publicar.{" "}
            <Link className="font-black underline" to="/access/empresa?voltar=campanha">
              Cadastrar a estrutura primeiro
            </Link>
            .
          </p>
        )}

        <section className="mt-6 rounded-lg border border-slate-800 bg-slate-900 p-5">
          <h2 className="text-sm font-black text-white">1. Criar a campanha</h2>

          <div className="mt-4 grid gap-4 md:grid-cols-2">
            <label className="block">
              <span className="text-xs font-black text-slate-300">
                Instrumento<span className="ml-1 text-red-300">*</span>
              </span>
              <select
                value={instrumentoId}
                onChange={(e) => setInstrumentoId(e.target.value)}
                className="mt-1 w-full rounded-md border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100"
              >
                {!instrumentos.length && (
                  <option value="">
                    {instrumentosLidos ? "Nenhum publicado" : "Não foi possível ler os instrumentos"}
                  </option>
                )}
                {instrumentos.map((item) => (
                  <option key={item.instrument_id} value={item.instrument_id}>
                    {item.title} — v{item.version}
                  </option>
                ))}
              </select>
            </label>

            <Campo
              rotulo="Título da campanha"
              valor={titulo}
              onChange={setTitulo}
              obrigatorio
              placeholder="Avaliação de riscos psicossociais 2026"
            />

            <label className="block">
              <span className="text-xs font-black text-slate-300">Abrangência</span>
              <select
                value={unidadeId}
                onChange={(e) => setUnidadeId(e.target.value)}
                className="mt-1 w-full rounded-md border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100"
              >
                <option value="">Organização inteira</option>
                {estabelecimentos.map((site) => (
                  <option key={site.unit_id} value={site.unit_id}>
                    {site.name} ({site.headcount})
                  </option>
                ))}
              </select>
              <span className="mt-1 block text-[11px] leading-4 text-slate-500">
                Uma campanha por organização soma o efetivo de todos os
                estabelecimentos e é o caminho normal. Campanha por
                estabelecimento só publica se aquele endereço sozinho vencer os
                dois portões.
              </span>
            </label>

            <Campo
              rotulo="Período de referência"
              valor={periodo}
              onChange={setPeriodo}
              obrigatorio
              placeholder="2026"
              dica="O período do PGR (Programa de Gerenciamento de Riscos) a que esta avaliação se refere."
            />

            <Campo
              rotulo="Efetivo do período de referência"
              valor={efetivo}
              onChange={setEfetivo}
              obrigatorio
              tipo="number"
              dica={
                efetivoTotal
                  ? `A estrutura cadastrada soma ${efetivoTotal} trabalhadores.`
                  : undefined
              }
            />

            <div />

            <Campo
              rotulo="Abertura da coleta"
              valor={abreEm}
              onChange={setAbreEm}
              obrigatorio
              tipo="datetime-local"
            />
            <Campo
              rotulo="Fechamento da coleta"
              valor={fechaEm}
              onChange={setFechaEm}
              obrigatorio
              tipo="datetime-local"
            />
          </div>

          {efetivoNumero > 0 && (
            <div className="mt-4 rounded-lg border border-cyan-900 bg-cyan-950/40 p-4 text-xs leading-5 text-cyan-100">
              {caminho === "aep" ? (
                <>
                  Com {efetivoNumero} trabalhadores nenhuma campanha publica
                  resultado — o piso de anonimato de {PISO_CAMPANHA} respostas é
                  absoluto. O caminho é a{" "}
                  <Link className="font-black underline" to="/nr1/aep">
                    <Sigla nome="AEP" />
                  </Link>
                  , obrigatória de todo modo e sem piso.
                </>
              ) : exigeCenso(efetivoNumero) ? (
                <>
                  Com {efetivoNumero} trabalhadores esta campanha só publica em{" "}
                  <strong>censo</strong>: {exigidoAgora} de {efetivoNumero}{" "}
                  respostas substantivas. Como responder é voluntário, uma única
                  recusa suspende o inventário — a <Sigla nome="AEP" /> deve
                  correr em paralelo.
                </>
              ) : (
                <>
                  Com {efetivoNumero} trabalhadores esta campanha precisa de{" "}
                  <strong>{exigidoAgora} respostas substantivas</strong> para
                  publicar (95% de confiança, margem de 5 pontos). Abaixo disso o
                  resultado descreve quem respondeu, não o trabalho da
                  organização.
                </>
              )}
            </div>
          )}

          {/* Os recortes que NAO vao publicar, ditos antes da coleta.
              Numa empresa com muitos enderecos pequenos quase nenhum recorte
              vence o portao de representatividade, e descobrir isso com o
              painel aberto na frente do cliente e a pior hora possivel. */}
          {efetivoNumero > 0 && estabelecimentos.length > 1 && (
            <div className="mt-3 rounded-lg border border-amber-900 bg-amber-950/40 p-4 text-xs leading-5 text-amber-100">
              <p className="font-black text-amber-200">
                O que cada estabelecimento publica sozinho
              </p>
              <ul className="mt-2 space-y-1">
                {estabelecimentos.map((site) => {
                  const exigido = exigidoNoRecorte(site.headcount);
                  // Exigir mais respostas do que existem pessoas não é "censo",
                  // é impossibilidade — e a tela dizia "só em censo (10 de 9)",
                  // que soa como meta apertada quando na verdade nenhuma adesão
                  // resolve. Acontece sempre que o efetivo é menor que o piso
                  // de anonimato: ali o portão que barra é o do anonimato, e o
                  // remédio não é insistir na coleta, é a AEP.
                  const impossivel = exigido === null || exigido > site.headcount;
                  return (
                    <li key={site.unit_id}>
                      <strong>{site.name}</strong> ({site.headcount}):{" "}
                      {impossivel
                        ? `abaixo do piso de anonimato (${PISO_RECORTE} respostas) — não publica recorte próprio em nenhuma hipótese, por mais adesão que haja.`
                        : exigeCenso(site.headcount)
                          ? `só em censo (${exigido} de ${site.headcount}).`
                          : `${exigido} respostas.`}
                    </li>
                  );
                })}
              </ul>
              <p className="mt-2 text-amber-100/80">
                Recorte que não vence o portão não some do relatório: ele entra
                no mesmo inventário como linha declarada insuficiente, com o
                portão que falhou e o caminho de remédio. Painel vazio seria lido
                como “não há risco aqui”, que é a única conclusão que a ausência
                de dado nunca autoriza.
              </p>
            </div>
          )}

          <div className="mt-4 grid gap-4">
            <label className="block">
              <span className="text-xs font-black text-slate-300">
                Aviso de finalidade aos trabalhadores
                <span className="ml-1 text-red-300">*</span>
              </span>
              <textarea
                value={finalidade}
                onChange={(e) => setFinalidade(e.target.value)}
                rows={3}
                placeholder="Por que a empresa está perguntando, o que será feito com o resultado e o que não será."
                className="mt-1 w-full rounded-md border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100 outline-none placeholder:italic placeholder:text-slate-600 focus:border-cyan-500"
              />
              <span className="mt-1 block text-[11px] leading-4 text-slate-500">
                Aparece antes da primeira pergunta. A base legal (<Sigla
                  nome="LGPD"
                />{" "}
                art. 7º II e art. 11 II “a”) é acrescentada pelo servidor — não
                precisa ser digitada, e digitá-la errado seria pior.
              </span>
            </label>

            <div className="grid gap-4 md:grid-cols-2">
              <Campo
                rotulo="Canal de apoio — nome"
                valor={canalRotulo}
                onChange={setCanalRotulo}
                obrigatorio
                placeholder="Programa de Apoio ao Empregado"
              />
              <Campo
                rotulo="Canal de apoio — como acessar"
                valor={canalDetalhe}
                onChange={setCanalDetalhe}
                obrigatorio
                placeholder="0800 000 0000, 24h, sigiloso"
              />
            </div>
            <p className="text-[11px] leading-4 text-slate-500">
              O banco recusa abrir coleta sem canal de apoio, e essa recusa é
              deliberada: a resposta é anônima, então ninguém consegue procurar
              quem sinalizou sofrimento. O canal é oferecido a todos no fim do
              questionário, igual para quem respondeu o quê.
            </p>
          </div>

          {tituloJaExiste && (
            <p className="mt-4 rounded border border-amber-800 bg-amber-950/50 p-3 text-[11px] leading-4 text-amber-100">
              <strong>Já existe uma campanha com este título</strong> —{" "}
              {ESTADO_DA_CAMPANHA[tituloJaExiste.status] || tituloJaExiste.status}
              , {identificacaoDaCampanha(tituloJaExiste)}. Criar outra com o
              mesmo nome é permitido e às vezes é o certo (um novo período de
              referência), mas as duas ficam parecidas em todas as telas
              seguintes: só o que está escrito acima as distingue, e título de
              campanha não se corrige depois. Se a intenção era continuar
              aquela, ela está na seção 2 e não precisa ser recriada.
            </p>
          )}

          <button
            type="button"
            disabled={salvando}
            onClick={criar}
            className="mt-5 rounded-lg bg-cyan-500 px-5 py-2.5 text-sm font-black text-cyan-950 hover:bg-cyan-400 disabled:opacity-60"
          >
            {salvando ? "Salvando..." : "Criar campanha em rascunho"}
          </button>

          {/* A confirmacao nasce AQUI, ao lado do botao. O aviso verde do topo
              da pagina fica fora da tela para quem acabou de rolar ate o fim
              deste formulario — e foi essa distancia que produziu campanhas
              duplicadas em 09/09/2026. */}
          {ultimaCriada && (
            <p className="mt-3 rounded border border-emerald-800 bg-emerald-950/50 p-3 text-[11px] leading-4 text-emerald-100">
              <strong>Criada:</strong> “{ultimaCriada.title}” —{" "}
              {identificacaoDaCampanha(ultimaCriada)}. Ela está como{" "}
              <strong>Rascunho</strong> na seção 2 abaixo, já selecionada, e
              ainda não coleta nada: falta abrir a coleta. Clicar de novo no
              botão acima cria uma <strong>segunda</strong> campanha, não abre
              esta.
            </p>
          )}
        </section>

        <section className="mt-5 rounded-lg border border-slate-800 bg-slate-900 p-5">
          <h2 className="text-sm font-black text-white">
            2. Abrir e encerrar a coleta
          </h2>
          <p className="mt-1 text-[11px] leading-4 text-slate-500">
            São dois atos, e o segundo é o que libera o resultado. Enquanto a
            coleta está aberta o painel só mostra adesão: uma coorte que ainda
            cresce pode ser deduzida uma resposta por vez, e nenhum piso protege
            disso.
          </p>
          {haHomonimas && (
            <p className="mt-3 rounded border border-amber-800 bg-amber-950/50 p-2.5 text-[11px] leading-4 text-amber-100">
              <strong>Há campanhas com o mesmo título nesta lista.</strong> A
              linha cinza abaixo de cada uma é o que as separa — período,
              abrangência, efetivo declarado, janela de coleta e hora de
              criação. Confira antes de selecionar: o convite é emitido na
              campanha que estiver selecionada, e o link emitido na campanha
              errada não pode ser transferido para a certa.
            </p>
          )}

          {emColeta.length > 1 && (
            <p className="mt-3 rounded border border-red-900 bg-red-950/60 p-2.5 text-[11px] leading-4 text-red-100">
              <strong>
                {emColeta.length} campanhas em coleta ao mesmo tempo.
              </strong>{" "}
              Cada uma é avaliada sozinha contra o efetivo que ela declarou, e
              nenhuma enxerga as respostas da outra. Dividir os convidados entre
              duas campanhas divide as respostas: duas metades não vencem o
              portão que a coorte inteira venceria, e o resultado é que{" "}
              <strong>nenhuma das duas publica</strong>. Se as duas cobrem o
              mesmo grupo de trabalhadores, concentre os convites em uma só.
            </p>
          )}

          <div className="mt-3 space-y-2">
            {campanhasVivas.map((campanha) => (
              <div
                key={campanha.campaign_id}
                className={`rounded border p-3 ${
                  selecionada?.campaign_id === campanha.campaign_id
                    ? "border-cyan-600 bg-cyan-950/40"
                    : "border-slate-700 bg-slate-950"
                }`}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <button
                    type="button"
                    onClick={() => setSelecionada(campanha)}
                    className="text-left text-sm font-black text-slate-100"
                  >
                    {campanha.title}
                  </button>
                  {/* O estado saia cru — DRAFT, OPEN, CLOSED — numa tela que a
                      empresa contratante abre na frente da diretoria dela. */}
                  <span className="text-[11px] font-bold uppercase tracking-wide text-slate-400">
                    {ESTADO_DA_CAMPANHA[campanha.status] || campanha.status}
                  </span>
                  {campanha.status === "draft" && (
                    <button
                      type="button"
                      disabled={salvando}
                      onClick={() => abrir(campanha)}
                      className="rounded bg-emerald-500 px-3 py-1.5 text-[11px] font-black text-emerald-950 hover:bg-emerald-400 disabled:opacity-60"
                    >
                      Abrir coleta
                    </button>
                  )}
                  {/* So no rascunho VAZIO, e so quando o servidor confirmou
                      que ele esta vazio. Com a contagem ausente o botao nao
                      aparece: oferecer uma acao que o servidor vai recusar e
                      pior do que nao oferecer. */}
                  {campanha.status === "draft" &&
                    campanha.invitations === 0 &&
                    (confirmandoCancelamento === campanha.campaign_id ? (
                      <span className="flex flex-wrap items-center gap-2">
                        <button
                          type="button"
                          disabled={salvando}
                          onClick={() => cancelar(campanha)}
                          className="rounded bg-slate-500 px-3 py-1.5 text-[11px] font-black text-slate-950 hover:bg-slate-400 disabled:opacity-60"
                        >
                          {salvando ? "Cancelando..." : "Confirmar cancelamento"}
                        </button>
                        <button
                          type="button"
                          onClick={() => setConfirmandoCancelamento(null)}
                          className="rounded border border-slate-600 px-3 py-1.5 text-[11px] font-black text-slate-300"
                        >
                          Manter
                        </button>
                      </span>
                    ) : (
                      <button
                        type="button"
                        disabled={salvando}
                        onClick={() =>
                          setConfirmandoCancelamento(campanha.campaign_id)
                        }
                        className="rounded border border-slate-600 px-3 py-1.5 text-[11px] font-black text-slate-400 hover:bg-slate-800 disabled:opacity-60"
                      >
                        Cancelar rascunho
                      </button>
                    ))}
                  {/* Encerrar existia so no painel, e la depois de selecionar
                      a campanha e carregar o resultado dela. Nesta tela — a do
                      ciclo: criar, abrir, convidar — o ciclo nao fechava. */}
                  {campanha.status === "open" &&
                    (confirmandoFecho === campanha.campaign_id ? (
                      <span className="flex flex-wrap items-center gap-2">
                        <button
                          type="button"
                          disabled={salvando}
                          onClick={() => fechar(campanha)}
                          className="rounded bg-red-500 px-3 py-1.5 text-[11px] font-black text-red-950 hover:bg-red-400 disabled:opacity-60"
                        >
                          {salvando ? "Encerrando..." : "Confirmar encerramento"}
                        </button>
                        <button
                          type="button"
                          onClick={() => setConfirmandoFecho(null)}
                          className="rounded border border-slate-600 px-3 py-1.5 text-[11px] font-black text-slate-300"
                        >
                          Cancelar
                        </button>
                      </span>
                    ) : (
                      <button
                        type="button"
                        disabled={salvando}
                        onClick={() => setConfirmandoFecho(campanha.campaign_id)}
                        className="rounded border border-amber-700 px-3 py-1.5 text-[11px] font-black text-amber-200 hover:bg-amber-900/40 disabled:opacity-60"
                      >
                        Encerrar coleta
                      </button>
                    ))}
                </div>
                {/* Titulo e estado nao bastavam para distinguir duas
                    campanhas homonimas, e a tela nao oferecia nenhum outro
                    dado — nem a data de criacao. */}
                <p className="mt-1 text-[11px] leading-4 text-slate-500">
                  {identificacaoDaCampanha(campanha)}
                </p>
                {/* Ausente nao e zero: ver o campo `invitations` no tipo. */}
                {typeof campanha.invitations === "number" && (
                  <p className="mt-0.5 text-[11px] font-bold leading-4 text-slate-400">
                    {campanha.invitations === 0
                      ? "Nenhum convite emitido nesta campanha."
                      : `${campanha.invitations} convite(s) emitido(s) nesta campanha.`}
                  </p>
                )}
                {confirmandoCancelamento === campanha.campaign_id && (
                  <p className="mt-2 rounded border border-slate-700 bg-slate-900 p-2 text-[11px] leading-4 text-slate-300">
                    <strong>Cancelar não apaga.</strong> A campanha continua
                    registrada e auditável; ela só sai da lista de trabalho e
                    passa a aparecer recolhida no fim desta seção. Cabe aqui
                    porque este rascunho não tem convite nenhum, não tem
                    resposta e não sustenta inventário — nada depende dele. Não
                    há como desfazer: o título fica ocupado e a campanha não
                    volta a rascunho.
                  </p>
                )}
                {confirmandoFecho === campanha.campaign_id && (
                  <p className="mt-2 rounded border border-red-900 bg-red-950/50 p-2 text-[11px] leading-4 text-red-100">
                    <strong>Encerrar não tem volta.</strong> A campanha não
                    reabre, e quem ainda não respondeu perde a chance — os links
                    pendentes param de funcionar. Em troca, é o encerramento que
                    torna o resultado legível e permite gerar o inventário.
                  </p>
                )}
              </div>
            ))}
            {!campanhasVivas.length && (
              <p className="text-xs text-slate-500">
                {campanhas.length
                  ? "Nenhuma campanha ativa — só campanhas canceladas."
                  : "Nenhuma campanha ainda."}
              </p>
            )}
          </div>

          {canceladas.length > 0 && (
            <details className="mt-3 rounded border border-slate-800 bg-slate-950">
              <summary className="cursor-pointer px-3 py-2 text-[11px] font-black text-slate-400">
                {canceladas.length} campanha(s) cancelada(s)
              </summary>
              <div className="space-y-2 border-t border-slate-800 px-3 py-3">
                {/* Recolhidas, nao apagadas: quem procura o que aconteceu com
                    um titulo que sumiu precisa achar a resposta aqui. */}
                {canceladas.map((campanha) => (
                  <p
                    key={campanha.campaign_id}
                    className="text-[11px] leading-4 text-slate-500"
                  >
                    <strong className="text-slate-400">{campanha.title}</strong>
                    <span className="block">
                      {identificacaoDaCampanha(campanha)}
                    </span>
                  </p>
                ))}
              </div>
            </details>
          )}
        </section>

        <section className="mt-5 rounded-lg border border-slate-800 bg-slate-900 p-5">
          <h2 className="text-sm font-black text-white">3. Emitir os convites</h2>
          {!selecionada ? (
            <p className="mt-2 text-xs text-slate-500">Selecione uma campanha acima.</p>
          ) : (
            <>
              {/* O estado saía CRU aqui — "(draft)" — enquanto a seção 2,
                  logo acima, já escrevia "Rascunho". É o mesmo defeito que o
                  comentário da seção 2 registra como corrigido, de volta na
                  seção seguinte: naquela vez corrigiu-se o lugar, não a regra. */}
              <p className="mt-2 text-xs leading-5 text-slate-400">
                Campanha selecionada:{" "}
                <strong className="text-slate-200">{selecionada.title}</strong> —{" "}
                {ESTADO_DA_CAMPANHA[selecionada.status] || selecionada.status}.
                <span className="mt-0.5 block text-[11px] text-slate-500">
                  {identificacaoDaCampanha(selecionada)}
                </span>
              </p>

              {emissaoImpossivel && (
                <p className="mt-3 rounded border border-red-900 bg-red-950/60 p-2.5 text-[11px] leading-4 text-red-100">
                  <strong>
                    Esta campanha está{" "}
                    {ESTADO_DA_CAMPANHA[selecionada.status] ||
                      selecionada.status}
                    , e convite emitido aqui nunca vai funcionar.
                  </strong>{" "}
                  Não existe caminho que reabra a coleta — a abertura só aceita
                  campanha em rascunho —, então o link nasceria morto e seria
                  mostrado uma única vez. Selecione na seção 2 a campanha em
                  coleta, ou crie uma nova.
                </p>
              )}

              {selecionada.status === "draft" && (
                <div className="mt-3 rounded border border-amber-800 bg-amber-950/50 p-2.5 text-[11px] leading-4 text-amber-100">
                  <strong>
                    Esta campanha está em rascunho: a coleta ainda não abriu.
                  </strong>{" "}
                  Os links emitidos agora existem, mas mostram “convite
                  indisponível” para o trabalhador até que a coleta seja aberta
                  e a data de abertura chegue. Preparar os convites antes é
                  legítimo — só não distribua ainda. Se a intenção era emitir
                  numa campanha que já está coletando, ela é outra: selecione-a
                  na seção 2.
                  <label className="mt-2 flex items-start gap-2 font-bold text-amber-50">
                    <input
                      type="checkbox"
                      checked={cienteRascunho}
                      onChange={(e) => setCienteRascunho(e.target.checked)}
                      className="mt-0.5"
                    />
                    <span>
                      Entendi: quero emitir agora e abrir a coleta depois.
                    </span>
                  </label>
                </div>
              )}

              <ol className="mt-3 list-decimal space-y-1.5 pl-5 text-xs leading-5 text-slate-400">
                <li>
                  Cole a lista de <strong className="text-slate-200">matrículas</strong>,
                  uma por linha. <strong className="text-slate-200">Nunca nomes</strong> —
                  não existe campo para nome de trabalhador no sistema.
                </li>
                <li>
                  Para atribuir o setor, escreva{" "}
                  <code className="text-cyan-300">matrícula;setor</code>. O setor é
                  casado pelo nome ou pelo código interno cadastrado em{" "}
                  <Link className="text-cyan-300 underline" to="/access/empresa?voltar=campanha">
                    Estrutura da empresa
                  </Link>
                  . Sem setor, a pessoa responde e conta para a campanha.
                </li>
                <li>
                  Confira a distribuição que aparece abaixo do campo, e só então
                  emita. O sistema mostra quantas pessoas caem em cada setor.
                </li>
                <li>
                  Baixe o arquivo de links na hora. Eles aparecem{" "}
                  <strong className="text-slate-200">uma única vez</strong>.
                </li>
              </ol>

              {/* O aviso vem antes do campo, e nao depois do erro. */}
              <p className="mt-3 rounded border border-amber-800 bg-amber-950/40 p-2.5 text-[11px] leading-4 text-amber-100">
                <strong>O setor é gravado no convite e não muda depois.</strong>{" "}
                Reemitir invalidaria o link que a pessoa já tem, então corrigir o
                setor de alguém já convidado exige campanha nova. Decida o
                agrupamento agora.
              </p>

              <details className="mt-3 rounded border border-slate-800 bg-slate-950">
                <summary className="cursor-pointer px-3 py-2 text-[11px] font-black text-cyan-300">
                  Como agrupar endereços e setores — boas práticas
                </summary>
                <div className="space-y-3 border-t border-slate-800 px-3 py-3 text-[11px] leading-5 text-slate-400">
                  <p>
                    <strong className="text-slate-200">
                      Endereço e setor não são a mesma coisa.
                    </strong>{" "}
                    O estabelecimento é a unidade de avaliação: recebe documento
                    de <Sigla nome="AEP" curta /> próprio e linha própria no
                    inventário. O setor é o recorte dentro dele. Cadastrar um
                    endereço a mais muda a entrega; um setor a mais muda só o
                    detalhamento do relatório.
                  </p>
                  <p>
                    <strong className="text-slate-200">
                      {PISO_RECORTE} é o número que decide.
                    </strong>{" "}
                    Setor com menos de {PISO_RECORTE} respostas não publica
                    recorte próprio em hipótese nenhuma — o piso olha o tamanho
                    do grupo, não a taxa de adesão. Insistir na comunicação
                    interna não resolve este caso.
                  </p>
                  <p>
                    <strong className="text-slate-200">
                      Agrupe por exposição semelhante, nunca para bater o número.
                    </strong>{" "}
                    O instrumento mede condições de trabalho. Juntar atendimento
                    com logística porque cada um tem seis pessoas produz uma
                    média de doze que não descreve nem um nem outro — e um plano
                    de ação endereçado a um setor que não existe na prática. Um
                    recorte declarado insuficiente é honesto; um recorte
                    publicado sobre um agrupamento artificial é pior que não ter.
                  </p>
                  <p>
                    <strong className="text-slate-200">
                      O que agrupa bem se parece com isto:
                    </strong>{" "}
                    mesma chefia imediata, mesma jornada, mesma natureza de
                    tarefa, mesma pressão de prazo. Dois turnos da mesma operação
                    agrupam bem. Dois departamentos que só compartilham o andar,
                    não.
                  </p>
                  <p>
                    <strong className="text-slate-200">
                      Na dúvida sobre o setor de alguém, deixe em branco.
                    </strong>{" "}
                    A pessoa responde e entra no total da campanha; só não forma
                    recorte. Chutar o setor contamina dois recortes de uma vez —
                    o que recebeu quem não era dele, e o que perdeu quem era.
                  </p>
                  <p>
                    <strong className="text-slate-200">A ordem que funciona:</strong>{" "}
                    cadastrar a estrutura, conferir o tamanho de cada setor,
                    juntar o que for pequeno <em>e</em> semelhante, e só então
                    emitir.
                  </p>
                </div>
              </details>

              <textarea
                value={lista}
                onChange={(e) => setLista(e.target.value)}
                rows={10}
                spellCheck={false}
                placeholder={"10432;Operações\n10433;Comercial\n10434"}
                className="mt-3 w-full rounded-md border border-slate-700 bg-slate-950 px-3 py-2 font-mono text-xs text-slate-100 outline-none focus:border-cyan-500"
              />

              <div className="mt-2 flex flex-wrap gap-3 text-[11px] text-slate-400">
                <span>{linhasInterpretadas.length} matrícula(s) na lista</span>
                <span>·</span>
                <span>
                  {linhasInterpretadas.filter((l) => l.unit_id).length} com setor
                  reconhecido
                </span>
                {setores.length > 0 && (
                  <>
                    <span>·</span>
                    <span>{setores.length} setor(es) cadastrado(s)</span>
                  </>
                )}
              </div>

              {porSetor.length > 0 && (
                <div className="mt-3 rounded border border-slate-800 bg-slate-950 p-3">
                  <p className="text-[11px] font-black text-slate-300">
                    Como esta lista se distribui pelos setores
                  </p>
                  <div className="mt-2 flex flex-wrap gap-1.5">
                    {porSetor.map((setor) => (
                      <span
                        key={setor.unitId}
                        title={
                          setor.pessoas < PISO_RECORTE
                            ? `Abaixo do piso de ${PISO_RECORTE}: não publicará recorte próprio.`
                            : "Alcança o piso, se a adesão acompanhar."
                        }
                        className={`rounded-full px-2.5 py-1 text-[10px] font-black ${
                          setor.pessoas < PISO_RECORTE
                            ? "border border-amber-800 bg-amber-950/60 text-amber-100"
                            : "border border-slate-700 text-slate-300"
                        }`}
                      >
                        {setor.nome} · {setor.pessoas}
                      </span>
                    ))}
                    {semSetor > 0 && (
                      <span className="rounded-full border border-slate-700 px-2.5 py-1 text-[10px] font-black text-slate-500">
                        sem setor · {semSetor}
                      </span>
                    )}
                  </div>

                  {setoresAbaixoDoPiso.length > 0 && (
                    <p className="mt-2 rounded border border-amber-900 bg-amber-950/50 p-2 text-[11px] leading-4 text-amber-100">
                      <strong>
                        {setoresAbaixoDoPiso.length} setor(es) abaixo de{" "}
                        {PISO_RECORTE} pessoas
                      </strong>{" "}
                      não publicarão recorte próprio — entram no inventário como
                      linha declarada insuficiente, com o portão e o caminho de
                      remédio. Se algum deles for semelhante a outro em condição
                      de trabalho, agrupar agora resolve. Se não for, o correto é
                      deixar como está.
                    </p>
                  )}

                  {/* Convidado nao e respondente, e confundir os dois faz a
                      pessoa achar que resolveu quando nao resolveu. */}
                  <p className="mt-2 text-[10px] leading-4 text-slate-600">
                    Estes são convidados, não respostas. O piso de {PISO_RECORTE}{" "}
                    conta respostas substantivas: um setor com exatamente{" "}
                    {PISO_RECORTE} convidados só publica se todos responderem.
                  </p>
                </div>
              )}

              {setoresNaoEncontrados.length > 0 && (
                <p className="mt-2 rounded border border-amber-900 bg-amber-950/60 p-2 text-[11px] leading-4 text-amber-100">
                  Setor não encontrado na estrutura:{" "}
                  {setoresNaoEncontrados.slice(0, 8).join(", ")}
                  {setoresNaoEncontrados.length > 8 && " …"}. Essas pessoas entram
                  sem setor — respondem e contam para a campanha, mas não formam
                  recorte próprio.{" "}
                  {/* Dizer que nao encontrou sem dizer o que existe deixa quem
                      le sem nada para fazer: o nome tem de bater com o
                      cadastro, e o cadastro nao estava a vista. */}
                  {setores.length ? (
                    <>
                      Os setores cadastrados são:{" "}
                      <strong>{setores.map((s) => s.name).join(", ")}</strong> —
                      o casamento é pelo nome ou pelo código interno, e não por
                      semelhança.
                    </>
                  ) : (
                    <>
                      Nenhum setor está cadastrado nesta empresa: enquanto for
                      assim, toda linha com setor cai aqui.
                    </>
                  )}
                </p>
              )}

              {jaConvidados.length > 0 && (
                <p className="mt-2 rounded border border-amber-900 bg-amber-950/60 p-2 text-[11px] leading-4 text-amber-100">
                  <strong>
                    {jaConvidados.length} matrícula(s) já tinham convite nesta
                    campanha e não receberam link novo:
                  </strong>{" "}
                  {jaConvidados.slice(0, 12).join(", ")}
                  {jaConvidados.length > 12 && " …"}. O convite original continua
                  valendo, com o setor que foi atribuído na emissão dele — reemitir
                  invalidaria o link que a pessoa já tem. Para trocar o setor de
                  quem já foi convidado, a saída é uma campanha nova.
                </p>
              )}

              {duplicadas.length > 0 && (
                <p className="mt-2 rounded border border-red-900 bg-red-950/60 p-2 text-[11px] leading-4 text-red-100">
                  Matrícula repetida: {duplicadas.slice(0, 8).join(", ")}
                  {duplicadas.length > 8 && " …"}
                </p>
              )}

              {/* O portao so aparecia na CRIACAO da campanha, junto do
                  efetivo digitado. Na hora de emitir — que e a hora em que o
                  numero de convidados existe — a tela deixava emitir oito
                  convites numa campanha que declarou quinze trabalhadores e
                  exige censo, sem uma palavra. A campanha ia inteira ate o
                  fechamento para so entao nao publicar nada. */}
              {alcanceInsuficiente && (
                <p className="mt-3 rounded border border-red-900 bg-red-950/60 p-2.5 text-[11px] leading-4 text-red-100">
                  <strong>
                    Com {alcanceMaximo} convite(s), esta campanha não publica
                    resultado nenhum.
                  </strong>{" "}
                  Ela declarou {selecionada.target_headcount} trabalhadores, e
                  nesse tamanho o portão de representatividade exige{" "}
                  {exigidoNaSelecionada} respostas substantivas
                  {exigidoNaSelecionada === selecionada.target_headcount
                    ? " — censo: todo mundo responde"
                    : ""}
                  .{" "}
                  {convitesJaEmitidos === null
                    ? "Contando só os convites desta emissão"
                    : `Contando os ${convitesJaEmitidos} já emitidos mais estes`}
                  , o máximo alcançável seriam {alcanceMaximo} respostas — e
                  isso supondo adesão de 100%, que não acontece. Faltariam{" "}
                  {Math.max(0, (exigidoNaSelecionada || 0) - alcanceMaximo)}{" "}
                  pessoa(s). Convide o efetivo inteiro, ou, se o efetivo
                  declarado estiver errado, crie uma campanha nova com o número
                  certo: campanha não aceita edição.
                </p>
              )}

              <button
                type="button"
                disabled={
                  salvando ||
                  !linhasInterpretadas.length ||
                  emissaoImpossivel ||
                  (selecionada.status === "draft" && !cienteRascunho)
                }
                onClick={gerarConvites}
                className="mt-4 rounded-lg bg-amber-500 px-5 py-2.5 text-sm font-black text-amber-950 hover:bg-amber-400 disabled:opacity-50"
              >
                {salvando
                  ? "Emitindo..."
                  : `Emitir ${linhasInterpretadas.length} convite(s)`}
              </button>

              {convites.length > 0 && (
                <div className="mt-5 rounded-lg border border-emerald-800 bg-emerald-950/40 p-4">
                  <p className="text-sm font-black text-emerald-200">
                    {convites.length} link(s) emitido(s) — visíveis uma única vez
                  </p>
                  <p className="mt-2 text-xs leading-5 text-emerald-100">
                    O servidor guardou o resumo criptográfico de cada link, não o
                    link. Saindo desta tela sem baixar o arquivo, a única saída é
                    reemitir — o que invalida os já distribuídos.
                  </p>
                  {/* O unico ponto do sistema em que matricula e link convivem.
                      Nao e descuido: sem esse par ninguem consegue entregar o
                      convite a pessoa certa. Mas ele existe so nesta tela e
                      nesse arquivo, e enquanto o arquivo existir alguem pode
                      abrir cada link e ver qual recusa — descobrindo QUEM
                      respondeu. O controle nao e tecnico, e de guarda. */}
                  <p className="mt-2 rounded border border-amber-800 bg-amber-950/50 p-2 text-xs leading-5 text-amber-100">
                    <strong>Apague o arquivo depois de distribuir.</strong> Ele é
                    o único lugar onde matrícula e link aparecem juntos — o FROID
                    nunca guarda esse par. Enquanto ele existir, quem o tiver
                    consegue descobrir <em>quem</em> já respondeu (não o que
                    respondeu, que ninguém consegue). Distribuiu, apagou.
                  </p>
                  <div className="mt-3 flex flex-wrap gap-2">
                    <button
                      type="button"
                      onClick={baixarCsv}
                      className="rounded bg-emerald-500 px-4 py-2 text-xs font-black text-emerald-950 hover:bg-emerald-400"
                    >
                      Baixar CSV (matrícula ; link)
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        void navigator.clipboard?.writeText(montarCsv(convites));
                        setAviso("Lista copiada para a área de transferência.");
                      }}
                      className="rounded border border-emerald-700 px-4 py-2 text-xs font-black text-emerald-200 hover:bg-emerald-900"
                    >
                      Copiar
                    </button>
                  </div>
                  <div className="mt-3 max-h-64 overflow-y-auto rounded border border-emerald-900 bg-slate-950 p-2">
                    <table className="w-full text-left text-[11px]">
                      <thead className="text-emerald-300">
                        <tr>
                          <th className="p-1">Matrícula</th>
                          <th className="p-1">Link</th>
                        </tr>
                      </thead>
                      <tbody className="font-mono text-slate-300">
                        {convites.map((convite) => (
                          <tr key={convite.token} className="border-t border-slate-800">
                            <td className="p-1">{convite.payroll_number}</td>
                            <td className="break-all p-1">
                              {linkDoConvite(convite.token)}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {/* Reemissao: acao separada, e nao um segundo clique no botao de
                  emitir. O efeito e destrutivo — o link anterior morre — e
                  precisa de um gesto proprio para nao acontecer por engano no
                  meio da distribuicao normal. */}
              <div className="mt-6 rounded-lg border border-slate-700 bg-slate-950 p-4">
                <p className="text-xs font-black text-slate-200">
                  Alguém perdeu o link?
                </p>
                <p className="mt-1 text-[11px] leading-4 text-slate-400">
                  Cole as matrículas, uma por linha. Cada uma recebe um link
                  novo, e <strong>o link anterior dela para de funcionar</strong>.
                  O setor atribuído na emissão original é mantido. Quem já
                  respondeu não recebe link novo — responder duas vezes contaria
                  a mesma pessoa duas vezes na coorte.
                </p>
                <textarea
                  value={listaReemissao}
                  onChange={(e) => setListaReemissao(e.target.value)}
                  rows={3}
                  placeholder={"1042\n1043"}
                  className="mt-2 w-full rounded-md border border-slate-700 bg-slate-900 px-3 py-2 font-mono text-xs text-slate-100 outline-none focus:border-cyan-500"
                />
                {semConvitePendente.length > 0 && (
                  <p className="mt-2 rounded border border-amber-900 bg-amber-950/60 p-2 text-[11px] leading-4 text-amber-100">
                    Sem convite pendente nesta campanha:{" "}
                    {semConvitePendente.slice(0, 12).join(", ")}
                    {semConvitePendente.length > 12 && " …"}. Não recebem link
                    novo. A tela não diz o motivo de propósito — pode ser que a
                    pessoa já tenha respondido, pode ser que nunca tenha sido
                    convidada, e distinguir os dois entregaria a quem tem esta
                    lista a relação de quem respondeu.
                  </p>
                )}
                <button
                  type="button"
                  disabled={salvando || !listaReemissao.trim()}
                  onClick={reemitir}
                  className="mt-3 rounded-lg border border-amber-700 px-4 py-2 text-xs font-black text-amber-200 hover:bg-amber-900/40 disabled:opacity-50"
                >
                  {salvando ? "Reemitindo..." : "Reemitir convite"}
                </button>
              </div>
            </>
          )}
        </section>

        <GlossarioDeSiglas termos={["NR-1", "PGR", "AEP", "LGPD"]} />
      </main>
      <Nr1ExplicaPainel
        organizationId={organizationId}
        verbeteSugerido="ordem-dos-atos"
        contexto="Campanha e convites"
      />
      </div>
    </div>
  );
};

export default Nr1Campaign;
