import React, { useCallback, useEffect, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";

import type { FroidUser } from "../App";
import { apiUrl } from "../lib/api";
import { acceptanceFor, documentosDaAudiencia, ehPoliticaDePrivacidade, loadLegalCatalog, type LegalCatalog } from "../lib/legal";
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
import { FuncoesLideranca, type ResumoDaGovernanca } from "../components/nr1/FuncoesLideranca";

/**
 * Cadastro guiado da empresa contratante do NR-1.
 *
 * Não é uma variação do cadastro de clínica. A empresa entra como
 * `account_type: "nr1_company"`, que produz uma organização do tipo
 * `enterprise` — e é só nesse tipo que o servidor retira dos papéis do
 * empregador as permissões clínicas identificadas. Cadastrada como clínica, a
 * empresa manteria acesso a prontuário, que é exatamente a fronteira que o
 * produto existe para sustentar.
 *
 * A ordem dos passos segue a dependência real, não a estética: sem organização
 * não há unidade; sem estabelecimento não há setor; sem setor não há recorte
 * publicável. O piso de anonimato é avisado no passo em que o efetivo é
 * digitado, e não no fim — descobrir que a unidade é pequena depois de montar
 * tudo é a conversa ruim que a página de diagnóstico existe para evitar.
 */

// O aviso de porte deixou de ser uma constante. Havia um `PISO_UNIDADE = 75`
// aqui, herdado de quando o unico portao era o de anonimato (50 respostas com
// adesao de ~65%). Desde a migration 025 vale tambem o portao de
// representatividade, e ele depende do efetivo: abaixo de 98 pessoas a amostra
// necessaria alcanca o quadro inteiro e a unidade so publica em censo. Manter
// os 75 fazia a tela prometer resultado que o banco ia suprimir.
function avisoDeRecorte(efetivo: number): string | null {
  const exigido = exigidoNoRecorte(efetivo);
  if (exigido === null || efetivo <= 0) return null;
  if (exigeCenso(efetivo)) {
    return (
      `Uma unidade de ${efetivo} trabalhadores só publica recorte próprio em ` +
      `censo: as ${efetivo} precisam responder. Abaixo de 98 pessoas a amostra ` +
      "necessária para falar pelo efetivo alcança o quadro inteiro — é onde o " +
      "Guia MTE indica diálogo e observação da atividade no lugar do questionário."
    );
  }
  return (
    `Uma unidade de ${efetivo} trabalhadores precisa de ${exigido} respostas ` +
    "substantivas para publicar recorte próprio."
  );
}

const CONTATO = "froid@froid.com.br";

// "Grupos por função" (Leitura de Governança; "Funções de liderança" até
// 01/12/2026, quando passou a valer também para a linha de frente) entrou em 30/11/2026 entre
// Setores e Valor: depende dos estabelecimentos e alimenta o valor. Valor e
// Conferência passaram de 4 e 5 para 5 e 6.
const ETAPAS = [
  "A empresa", "Estabelecimentos", "Setores", "Grupos por função", "Valor", "Conferência",
];

// Um so formato para os tres botoes do cabecalho.
const BOTAO_NAV =
  "flex min-h-[44px] items-center justify-center gap-2 rounded-lg border border-cyan-700 bg-cyan-950 px-3 py-2 text-center text-xs font-black leading-tight text-cyan-100 shadow-sm shadow-black/30 transition hover:border-cyan-500 hover:bg-cyan-900 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-cyan-400 active:translate-y-px sm:min-w-[9rem]";
const ICONE_NAV =
  "h-4 w-4 shrink-0 fill-none stroke-current stroke-2 [stroke-linecap:round] [stroke-linejoin:round]";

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

type Props = {
  user: FroidUser | null;
  onUserChange?: (user: FroidUser) => void;
  onLogout?: () => void;
};

function token() {
  return localStorage.getItem("froid_token") || "";
}

async function chamar(caminho: string, init?: RequestInit) {
  const resposta = await fetch(apiUrl(caminho), {
    ...init,
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${token()}`,
      ...(init?.headers || {}),
    },
  });
  const texto = await resposta.text();
  const corpo = texto ? JSON.parse(texto) : {};
  if (!resposta.ok) {
    const erro = new Error(corpo?.detail || `falha ${resposta.status}`);
    // O corte de acesso nao e uma falha do preenchimento. Tratar os dois do
    // mesmo jeito faz a pessoa reler o formulario atras de um erro que nao
    // esta la.
    //
    // Ate 09/09/2026 este ramo se chamava "aguardando liberacao" e era o
    // caminho NORMAL de toda empresa recem-cadastrada: o 403 vinha com
    // `approval_pending`. A liberacao previa acabou; o 403 que restou vem com
    // `access_blocked` e significa conta cortada.
    (erro as Error & { acessoCortado?: boolean }).acessoCortado =
      resposta.status === 403 && Boolean(corpo?.access_blocked);
    throw erro;
  }
  return corpo;
}

type FaixaDePrecoNr1 = {
  order: number;
  lowerBound: number;
  upperBound: number | null;
  workerPriceCents: number;
  workerPriceLabel: string;
};

type TabelaDePrecoNr1 = {
  code: string;
  version: string;
  baseEstablishmentCents: number;
  baseEstablishmentLabel: string;
  tiers: FaixaDePrecoNr1[];
  sha256: string;
};

type SimulacaoNr1 = {
  workers: number;
  establishments: number;
  baseSubtotalCents: number;
  workersSubtotalCents: number;
  monthlyTotalCents: number;
  perWorkerMonthCents: number;
  monthlyTotalLabel: string;
  perWorkerMonthLabel: string;
  baseSubtotalLabel: string;
  tierBreakdown: Array<{
    order: number;
    workersInTier: number;
    workerPriceCents: number;
    subtotalCents: number;
    subtotalLabel: string;
  }>;
  pricingTable: { code: string; version: string; sha256: string };
};

// Cada etapa e um link para ela. Etapa cujo pre-requisito ainda nao existe
// (empresa nao salva, nenhum estabelecimento, valor nao registrado) fica
// travada e diz por que, em vez de abrir uma tela que quebraria.
const Passo: React.FC<{
  numero: number;
  atual: number;
  titulo: string;
  onIr: (numero: number) => void;
  bloqueio?: string;
}> = ({ numero, atual, titulo, onIr, bloqueio }) => (
  <button
    type="button"
    onClick={() => onIr(numero)}
    disabled={Boolean(bloqueio) || atual === numero}
    aria-current={atual === numero ? "step" : undefined}
    title={bloqueio || (atual === numero ? `Você está em: ${titulo}` : `Ir para a etapa ${numero}: ${titulo}`)}
    className={`flex items-center gap-2 rounded-full py-1 pl-1 pr-3 transition ${
      bloqueio
        ? "cursor-not-allowed opacity-60"
        : atual === numero
          ? "cursor-default bg-amber-500/10"
          : "hover:bg-slate-800 focus-visible:outline focus-visible:outline-2 focus-visible:outline-cyan-400"
    }`}
  >
    <span
      className={`flex h-7 w-7 items-center justify-center rounded-full text-xs font-black ${
        atual > numero
          ? "bg-emerald-600 text-white"
          : atual === numero
            ? "bg-amber-500 text-amber-950"
            : "bg-slate-700 text-slate-400"
      }`}
    >
      {atual > numero ? "✓" : numero}
    </span>
    <span
      className={`text-xs font-bold ${
        atual === numero
          ? "text-amber-300"
          : bloqueio
            ? "text-slate-500"
            : "text-slate-300 underline decoration-slate-600 underline-offset-4"
      }`}
    >
      {titulo}
    </span>
  </button>
);

const Campo: React.FC<{
  rotulo: string;
  valor: string;
  onChange: (v: string) => void;
  obrigatorio?: boolean;
  placeholder?: string;
  tipo?: string;
}> = ({ rotulo, valor, onChange, obrigatorio, placeholder, tipo = "text" }) => (
  <label className="block">
    <span className="text-xs font-black text-slate-300">
      {rotulo}
      {obrigatorio && <span className="ml-1 text-red-300">*</span>}
    </span>
    <input
      type={tipo}
      value={valor}
      placeholder={placeholder}
      onChange={(e) => onChange(e.target.value)}
      className="mt-1 w-full rounded-md border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100 outline-none focus:border-amber-500"
    />
  </label>
);

export const Nr1CompanyOnboarding: React.FC<Props> = ({ user, onUserChange, onLogout }) => {
  // Quem chega pela tela de campanha ("Estrutura da empresa") precisa de um
  // caminho de volta. Sem ele, em 01/12/2026, o dono voltou pelo painel,
  // recomeçou a campanha do zero e ficou com dois rascunhos.
  const [parametrosDaUrl] = useSearchParams();
  const voltarParaCampanha = parametrosDaUrl.get("voltar") === "campanha";
  const [passo, setPasso] = useState(1);
  const [erro, setErro] = useState("");
  const [salvando, setSalvando] = useState(false);

  const [razaoSocial, setRazaoSocial] = useState("");
  const [nomeFantasia, setNomeFantasia] = useState("");
  const [cnpj, setCnpj] = useState("");
  const [responsavel, setResponsavel] = useState(user?.name || "");
  const [cargo, setCargo] = useState("");
  // O empregador e controlador do dado agregado, e a base legal do
  // tratamento e obrigacao legal (LGPD art. 7o II e art. 11 II "a"), nao
  // consentimento do trabalhador — que a relacao de hierarquia
  // comprometeria. Reconhecer isso e ato dele, e por isso e uma caixa que
  // ele marca, e nao um campo que o formulario preenche sozinho.
  const [reconhece, setReconhece] = useState(false);
  const [acessoCortado, setAcessoCortado] = useState(false);
  // O contrato do NR-1 e um documento proprio, com objeto proprio. Ate
  // 22/08/2026 a empresa nao assinava nada — required_document_keys devolvia
  // o contrato de PROFISSIONAL para ela, o que teria produzido registro
  // juridico falso se o aceite estivesse ligado.
  const [catalogo, setCatalogo] = useState<LegalCatalog | null>(null);
  // Qual documento está aberto para leitura, por chave. Era um booleano
  // quando havia um documento só; agora são dois — contrato e termos —
  // e abrir um fecha o outro, que é o que se espera de uma sanfona.
  const [documentoAberto, setDocumentoAberto] = useState("");
  const [contratoAceito, setContratoAceito] = useState(false);
  const [valor, setValor] = useState<SimulacaoNr1 | null>(null);
  const [tabelaDePreco, setTabelaDePreco] = useState<TabelaDePrecoNr1 | null>(null);
  const [valorConfirmado, setValorConfirmado] = useState(false);
  const [erroDoValor, setErroDoValor] = useState("");
  const [confirmandoValor, setConfirmandoValor] = useState(false);
  const [telefone, setTelefone] = useState("");

  const [unidades, setUnidades] = useState<Unidade[]>([]);
  const [novoSite, setNovoSite] = useState({ name: "", headcount: "", code: "" });
  const [novoSetor, setNovoSetor] = useState({ name: "", headcount: "", parent: "" });
  /** Efetivo sendo digitado na correcao de um estabelecimento, por unit_id. */
  const [efetivoEditado, setEfetivoEditado] = useState<Record<string, string>>({});

  // A organização nasce no passo 1, e o usuário recém-criado não tem
  // active_organization_id em lugar nenhum. O id chega na resposta do próprio
  // salvamento; sem guardá-lo aqui, a chamada do passo 2 sairia com a URL
  // truncada em /api/organizations//nr1/units.
  const [organizationId, setOrganizationId] = useState(
    user?.active_organization_id || "",
  );

  // A empresa JA cadastrada precisava redigitar tudo para chegar aos
  // estabelecimentos, e isso e um beco.
  //
  // `setPasso(2)` so acontecia dentro de `salvarEmpresa`, e os campos do passo
  // 1 nasciam vazios. Quem voltasse para acrescentar uma filial — que e
  // exatamente o motivo pelo qual esta rota continua alcancavel — caia num
  // formulario em branco cuja unica saida para a frente era reescrever razao
  // social, CNPJ e responsavel. Na frente de um cliente, redigitar o CNPJ dele
  // para conseguir cadastrar a filial e o momento em que o produto parece
  // frageil.
  const [jaCadastrada, setJaCadastrada] = useState(false);

  useEffect(() => {
    let ativo = true;
    chamar("/api/professional/profile")
      .then((dados) => {
        if (!ativo) return;
        const perfil = dados?.profile;
        if (!perfil) return;
        // A empresa pode ser o cadastro PRIMÁRIO desta conta ou o segundo,
        // acrescentado por uma clínica que contratou a avaliação. Ler só
        // `account_type` deixava a clínica sem pré-preenchimento nenhum: ela
        // reabriria a tela e encontraria os campos vazios, como se o cadastro
        // que acabou de fazer não existisse.
        const segundo =
          perfil.second_account &&
          String(perfil.second_account.account_type || "") === "nr1_company"
            ? perfil.second_account
            : null;
        const empresa =
          String(perfil.account_type || "") === "nr1_company" ? perfil : segundo;
        if (!empresa) return;
        setJaCadastrada(true);
        setRazaoSocial((v) => v || String(empresa.organization_legal_name || ""));
        setNomeFantasia((v) => v || String(empresa.organization_name || ""));
        setCnpj((v) => v || String(empresa.organization_document || ""));
        setResponsavel((v) => v || String(perfil.owner_name || ""));
        setCargo((v) => v || String(perfil.profession || ""));
        setTelefone((v) => v || String(perfil.phone || ""));
        // O reconhecimento de tratamento de dados e fato ja registrado, e
        // remarca-lo a cada visita seria pedir duas vezes a mesma declaracao.
        if (perfil.lgpd_acknowledged) setReconhece(true);
        // `contratoAceito` NUNCA e pre-marcado. Ele nao descreve um fato
        // gravado: e o ato que a pessoa esta praticando agora, e marca-lo por
        // ela e assinar no lugar dela.
        if (!organizationId) {
          // A organização da EMPRESA, e não a primeira da lista. Numa conta com
          // os dois produtos a primeira pode ser a clínica, e
          // `_require_enterprise_context` devolve 409 para ela — a tela
          // quebraria no passo seguinte, sobre um cadastro recém-aceito.
          const organizacoes = Array.isArray(dados?.organizations)
            ? dados.organizations
            : [];
          const empresaNr1 =
            organizacoes.find(
              (item: any) => String(item?.organization_type || "") === "enterprise",
            ) || null;
          if (empresaNr1?.organization_id) {
            setOrganizationId(String(empresaNr1.organization_id));
          }
        }
      })
      // Perfil indisponivel nao trava o cadastro novo, que e o caminho em que
      // ele legitimamente nao existe.
      .catch(() => undefined);
    return () => {
      ativo = false;
    };
  }, [organizationId]);

  const [unidadesLidas, setUnidadesLidas] = useState(false);
  const [falhaAoLerUnidades, setFalhaAoLerUnidades] = useState(false);
  const carregarUnidades = useCallback(async () => {
    if (!organizationId) return;
    try {
      const dados = await chamar(`/api/organizations/${organizationId}/nr1/units`);
      setUnidades(dados.units || []);
      setUnidadesLidas(true);
      setFalhaAoLerUnidades(false);
    } catch (e) {
      setFalhaAoLerUnidades(true);
      const falha = e as Error & { acessoCortado?: boolean };
      if (falha.acessoCortado) setAcessoCortado(true);
      setErro(String(falha.message));
    }
  }, [organizationId]);

  // Carrega assim que a organizacao existe, e nao so a partir do passo 2: os
  // links das etapas decidem o que travar pela lista de estabelecimentos, e a
  // empresa ja cadastrada reabre a tela no passo 1. Com a lista ainda vazia por
  // nao ter sido lida, a trava diria "cadastre um estabelecimento" a quem ja
  // tem — afirmando uma ausencia que ninguem apurou.
  useEffect(() => {
    void carregarUnidades();
  }, [passo, carregarUnidades]);


  const estabelecimentos = useMemo(
    () => unidades.filter((u) => u.unit_type === "site"),
    [unidades],
  );

  // A etapa mais adiantada ja alcancada nesta visita. A Conferencia so abre
  // depois que o valor foi registrado (confirmarValor leva ao passo 6);
  // pular para ela pelo link seria contornar o aceite do valor.
  const [maisLonge, setMaisLonge] = useState(1);
  useEffect(() => {
    setMaisLonge((atual) => Math.max(atual, passo));
  }, [passo]);

  const bloqueioDaEtapa = (numero: number): string | undefined => {
    if (numero === 1) return undefined;
    if (!organizationId) return "Salve os dados da empresa primeiro.";
    if (numero >= 3 && !unidadesLidas)
      return falhaAoLerUnidades
        ? "Não foi possível ler os estabelecimentos cadastrados; veja o aviso na tela."
        : "Lendo os estabelecimentos cadastrados…";
    if (numero >= 3 && !estabelecimentos.length)
      return "Cadastre ao menos um estabelecimento primeiro.";
    if (numero >= 5 && !efetivoTotal)
      return "Informe o efetivo dos estabelecimentos: o valor é calculado sobre ele.";
    if (numero === 6 && maisLonge < 6)
      return "Confirme o valor na etapa 5 para chegar à conferência.";
    return undefined;
  };

  const irParaEtapa = (numero: number) => {
    if (bloqueioDaEtapa(numero)) return;
    setErro("");
    setPasso(numero);
    window.scrollTo({ top: 0, behavior: "smooth" });
  };
  const setores = useMemo(
    () => unidades.filter((u) => u.unit_type === "sector"),
    [unidades],
  );
  const efetivoTotal = useMemo(
    () => estabelecimentos.reduce((total, site) => total + site.headcount, 0),
    [estabelecimentos],
  );
  // Qual caminho de conformidade este porte sustenta. O passo final deixou de
  // assumir campanha: uma empresa de 30 pessoas montava a estrutura inteira e
  // recebia uma lista do que faltava "antes da primeira campanha" que nunca
  // ia publicar nada. A AEP, que atende essa empresa e e obrigatoria para ela,
  // nao era sequer mencionada.
  const caminho = caminhoDoPorte(efetivoTotal);

  /** O valor vem do motor, e nunca e calculado aqui.
   *
   *  Repetir a formula no painel criaria mais uma copia do preco — e ate
   *  11/09/2026 havia doze, com tres bases diferentes circulando ao mesmo
   *  tempo. A tela pergunta e mostra; se a resposta nao vier, ela diz isso e
   *  nao deixa confirmar. */
  /** Por que o valor NAO pode ser calculado, dito ao cliente.
   *
   *  Antes, `carregarValor` saia em silencio quando faltava efetivo: nem valor
   *  nem erro eram preenchidos, e a tela ficava em "Calculando…" para sempre,
   *  com o botao de confirmar apagado e nenhuma explicacao. Um cliente real
   *  parou ai em 25/11/2026 com 1 estabelecimento de efetivo 0. Falta de dado
   *  do cliente nao e "calculando": e uma pendencia com endereco. */
  const faltaParaCalcular = !organizationId
    ? "A empresa ainda não foi registrada nesta sessão. Volte ao passo 1 e salve o cadastro."
    : !estabelecimentos.length
      ? "Nenhum estabelecimento cadastrado. O valor tem base por estabelecimento."
      : !efetivoTotal
        ? "O efetivo total está em 0: nenhum estabelecimento tem o número de trabalhadores informado. O valor mensal é calculado sobre esse número."
        : "";

  const carregarValor = useCallback(async () => {
    if (!organizationId || !efetivoTotal || !estabelecimentos.length) {
      // Sem dado nao ha calculo — e sem valor velho na tela, que descreveria
      // uma estrutura que ja nao e a cadastrada.
      setValor(null);
      setTabelaDePreco(null);
      setErroDoValor("");
      return;
    }
    setErroDoValor("");
    try {
      const [simulacao, tabela] = await Promise.all([
        chamar(
          `/api/nr1/pricing/simulate?trabalhadores=${efetivoTotal}` +
            `&estabelecimentos=${estabelecimentos.length}`,
        ),
        chamar("/api/nr1/pricing/table"),
      ]);
      setValor(simulacao as SimulacaoNr1);
      setTabelaDePreco(tabela as TabelaDePrecoNr1);
    } catch (e) {
      setValor(null);
      setTabelaDePreco(null);
      setErroDoValor(String((e as Error).message));
    }
  }, [organizationId, efetivoTotal, estabelecimentos.length]);

  useEffect(() => {
    if (passo === 5) void carregarValor();
  }, [passo, carregarValor]);

  // Leitura de Governança na etapa Valor: o adicional só aparece quando a
  // estrutura cadastrada o sustenta, e o valor vem do servidor. A marcação
  // nasce desmarcada — cadastrar funções para simular não é contratar.
  const [governanca, setGovernanca] = useState<ResumoDaGovernanca | null>(null);
  const [contratarGovernanca, setContratarGovernanca] = useState(false);
  useEffect(() => {
    if (passo !== 5 || !organizationId) return;
    let ativo = true;
    chamar(`/api/organizations/${organizationId}/nr1/leitura-governanca`)
      .then((dados) => {
        if (!ativo) return;
        setGovernanca(dados as ResumoDaGovernanca);
        if (!(dados as ResumoDaGovernanca).adicional) setContratarGovernanca(false);
      })
      .catch(() => ativo && setGovernanca(null));
    return () => {
      ativo = false;
    };
  }, [passo, organizationId]);

  /** Grava o valor aceito ao lado do aceite do contrato.
   *
   *  O contrato remete a Proposta Comercial quanto a preco, prazo e vigencia
   *  (clausulas 1.5, 13.1 e 14.1), e ate agora o sistema nao guardava nenhuma
   *  evidencia de QUAL proposta a empresa aceitou: numa discussao sobre valor,
   *  o contrato dizia "veja a Proposta" e nao havia proposta registrada.
   *
   *  O servidor RECALCULA antes de gravar, e recusa se o total exibido aqui
   *  nao for o vigente — tela desatualizada nao vira aceite de outro valor. */
  const confirmarValor = useCallback(async () => {
    if (!organizationId || !valor) return;
    setConfirmandoValor(true);
    setErroDoValor("");
    try {
      await chamar(`/api/organizations/${organizationId}/nr1/pricing/acceptance`, {
        method: "POST",
        body: JSON.stringify({
          accepted: true,
          monthly_total_cents: valor.monthlyTotalCents,
          // A escolha, nunca o valor: o servidor recalcula o adicional.
          leitura_governanca: Boolean(contratarGovernanca && governanca?.adicional),
        }),
      });
      setPasso(6);
    } catch (e) {
      setErroDoValor(String((e as Error).message));
    } finally {
      setConfirmandoValor(false);
    }
  }, [organizationId, valor, contratarGovernanca, governanca]);

  useEffect(() => {
    loadLegalCatalog("BR")
      .then(setCatalogo)
      // Catalogo indisponivel nao derruba o cadastro: o servidor decide se o
      // aceite e obrigatorio, e recusa sozinho se for.
      .catch(() => setCatalogo(null));
  }, []);

  // Os documentos que esta audiência aceita, menos a privacidade, que tem
  // caixa própria mais acima — reconhecer tratamento de dados e contratar
  // um serviço são dois atos, e juntá-los num só clique enfraquece os dois.
  const paraAceitar = documentosDaAudiencia(catalogo, "nr1_company").filter(
    ([chave]) => !ehPoliticaDePrivacidade(chave),
  );

  const salvarEmpresa = async () => {
    setErro("");
    if (!razaoSocial.trim() || !cnpj.trim() || !responsavel.trim()) {
      setErro("Razão social, CNPJ e responsável são obrigatórios.");
      return;
    }
    if (cnpj.replace(/\D/g, "").length !== 14) {
      setErro("O CNPJ precisa ter 14 dígitos.");
      return;
    }
    if (!reconhece) {
      setErro(
        "É preciso reconhecer o tratamento de dados antes de concluir o cadastro.",
      );
      return;
    }
    // O aceite e exigido SEMPRE nesta tela, e nao so quando
    // FROID_LEGAL_ACCEPTANCE_REQUIRED esta ligado no servidor.
    //
    // Aquela variavel e global e vale `false` por padrao — ela governa tambem
    // o cadastro clinico e o TCLE do paciente, onde o aceite pode ser
    // dispensavel conforme a jurisdicao. Aqui nao pode: este formulario
    // CONTRATA um servico pago de conformidade. Concluir a contratacao sem
    // prova de aceite produz exatamente o cenario que o comprovante existe
    // para evitar — e foi o que aconteceu no primeiro cadastro real, que
    // respondeu sucesso e deixou o livro de aceites vazio.
    //
    // O servidor grava o aceite valido mesmo com a exigencia desligada
    // (_validated_legal_acceptances registra o que e valido em qualquer caso),
    // entao basta a tela nao deixar passar sem ele.
    if (!paraAceitar.length) {
      setErro(
        "Os documentos desta contratação não puderam ser carregados, e sem " +
          "eles não há o que aceitar. Recarregue a página; se persistir, " +
          `escreva para ${CONTATO} — o cadastro não foi concluído de propósito, ` +
          "para não registrar contratação sem aceite.",
      );
      return;
    }
    if (!contratoAceito) {
      setErro("É preciso aceitar o contrato de prestação de serviço para continuar.");
      return;
    }
    setSalvando(true);
    try {
      const dados = await chamar("/api/professional/profile", {
        method: "POST",
        body: JSON.stringify({
          account_type: "nr1_company",
          owner_name: responsavel.trim(),
          organization_name: nomeFantasia.trim() || razaoSocial.trim(),
          organization_legal_name: razaoSocial.trim(),
          organization_document: cnpj.replace(/\D/g, ""),
          profession: cargo.trim(),
          phone: telefone.trim(),
          lgpd_acknowledged: true,
          lgpd_acknowledged_at: new Date().toISOString(),
          legal_jurisdiction: "BR",
          // Os documentos vêm do catálogo pela AUDIÊNCIA, e não fixados aqui.
          //
          // Fixá-los quebrou uma vez: em 25/08/2026 os termos se separaram em
          // "terms" (Psique) e "terms_nr1", e esta tela continuaria registrando
          // aceite dos termos do produto clínico. O servidor exige `terms_nr1`,
          // não receberia, e o cadastro responderia "sucesso" sem liberar o
          // acesso — que é o defeito mais caro de diagnosticar, porque parece
          // problema de permissão e está a três camadas de distância.
          //
          // A privacidade tem aceite próprio (`reconhece`); os demais seguem o
          // aceite do contrato, que é o que a pessoa marca na tela.
          legal_acceptances: Object.fromEntries(
            documentosDaAudiencia(catalogo, "nr1_company").map(([chave, doc]) => [
              chave,
              acceptanceFor(doc, ehPoliticaDePrivacidade(chave) ? reconhece : contratoAceito),
            ]),
          ),
        }),
      });
      const orgId = String(dados?.organization_id || "");
      if (!orgId) {
        // Falhar aqui com uma frase e melhor do que seguir para o passo 2 e
        // receber 404 numa URL truncada, que nao diz nada a quem esta
        // cadastrando.
        setErro(
          "A empresa foi salva, mas o servidor não devolveu o identificador da " +
            "organização. Recarregue a página; se persistir, escreva para " +
            `${CONTATO}.`,
        );
        return;
      }
      setOrganizationId(orgId);
      if (user && onUserChange) {
        onUserChange({
          ...user,
          active_organization_id: orgId,
          access_status: dados?.access_status ?? user.access_status,
        });
      }
      setPasso(2);
    } catch (e) {
      const falha = e as Error & { acessoCortado?: boolean };
      if (falha.acessoCortado) setAcessoCortado(true);
      setErro(String(falha.message));
    } finally {
      setSalvando(false);
    }
  };

  const criarUnidade = async (
    tipo: "site" | "sector",
    nome: string,
    efetivo: string,
    pai?: string,
    codigo?: string,
  ) => {
    setErro("");
    if (!nome.trim()) {
      setErro("Informe o nome.");
      return;
    }
    // Estabelecimento sem efetivo era aceito como 0 (`Number("") || 0`), e o
    // cliente so descobria duas etapas depois, numa tela de valor que nao
    // calculava. O efetivo do estabelecimento e a base do preco e do porte.
    if (tipo === "site" && !(Number(efetivo) > 0)) {
      setErro(
        "Informe o efetivo do estabelecimento — quantos trabalhadores ele tem. É sobre esse número que o valor mensal é calculado.",
      );
      return;
    }
    setSalvando(true);
    try {
      await chamar(`/api/organizations/${organizationId}/nr1/units`, {
        method: "POST",
        body: JSON.stringify({
          unit_type: tipo,
          name: nome.trim(),
          headcount: Number(efetivo) || 0,
          parent_unit_id: pai || null,
          external_code: codigo || "",
        }),
      });
      await carregarUnidades();
      if (tipo === "site") setNovoSite({ name: "", headcount: "", code: "" });
      else setNovoSetor({ name: "", headcount: "", parent: pai || "" });
    } catch (e) {
      const falha = e as Error & { acessoCortado?: boolean };
      if (falha.acessoCortado) setAcessoCortado(true);
      setErro(String(falha.message));
    } finally {
      setSalvando(false);
    }
  };

  /** Corrige o efetivo de um estabelecimento ja cadastrado.
   *
   *  O servidor sempre aceitou `headcount` no PATCH, mas a tela so oferecia
   *  "Arquivar" — e arquivar e recusado enquanto houver setor ativo. Quem
   *  errava o efetivo nao tinha como corrigi-lo daqui. */
  const corrigirEfetivo = async (unitId: string, efetivo: string) => {
    setErro("");
    if (!(Number(efetivo) > 0)) {
      setErro("Informe um efetivo maior que zero.");
      return;
    }
    setSalvando(true);
    try {
      await chamar(`/api/organizations/${organizationId}/nr1/units/${unitId}`, {
        method: "PATCH",
        body: JSON.stringify({ headcount: Number(efetivo) }),
      });
      await carregarUnidades();
      setEfetivoEditado((atual) => {
        const proximo = { ...atual };
        delete proximo[unitId];
        return proximo;
      });
    } catch (e) {
      const falha = e as Error & { acessoCortado?: boolean };
      if (falha.acessoCortado) setAcessoCortado(true);
      setErro(String(falha.message));
    } finally {
      setSalvando(false);
    }
  };

  const arquivar = async (unitId: string) => {
    setErro("");
    try {
      await chamar(`/api/organizations/${organizationId}/nr1/units/${unitId}`, {
        method: "PATCH",
        body: JSON.stringify({ status: "archived" }),
      });
      await carregarUnidades();
    } catch (e) {
      const falha = e as Error & { acessoCortado?: boolean };
      if (falha.acessoCortado) setAcessoCortado(true);
      setErro(String(falha.message));
    }
  };

  return (
    <div className="min-h-screen bg-slate-900 text-slate-100">
      <header className="border-b border-slate-700 bg-slate-900">
        {/* Os tres itens sao a navegacao da tela: mesma forma, mesmo tamanho,
            icone + rotulo, para que se leiam como botoes e nao como titulo
            solto. No celular dividem a largura em colunas iguais. */}
        <nav
          aria-label="Navegação"
          className={`mx-auto grid max-w-4xl gap-2 px-4 py-3 sm:flex sm:justify-end sm:gap-3 sm:px-5 ${
            onLogout ? "grid-cols-3" : "grid-cols-2"
          }`}
        >
          <Link to="/" title="Voltar ao início." className={`${BOTAO_NAV} sm:mr-auto`}>
            <svg aria-hidden="true" viewBox="0 0 24 24" className={ICONE_NAV}>
              <path d="M3 10.5 12 3l9 7.5" />
              <path d="M5 9.5V21h14V9.5" />
            </svg>
            <span className="text-amber-400">FROID NR-1</span>
          </Link>
          {voltarParaCampanha && (
            <Link
              to="/nr1/campanha"
              title="Voltar à tela de campanha e convites, sem perder a campanha que você estava preparando."
              className="flex min-h-[44px] items-center justify-center rounded-lg bg-amber-500 px-4 py-2 text-xs font-black text-amber-950 hover:bg-amber-400"
            >
              ← Voltar à campanha
            </Link>
          )}
          {/* Estrutura da empresa e onde nasce a duvida sobre setor pequeno
              demais para publicar recorte proprio. O verbete responde antes
              de a pessoa cadastrar errado e descobrir no fim do ciclo. */}
          <Link
            to="/nr1/explica?verbete=setor-pequeno"
            title="Perguntas sobre a norma, sobre a metodologia e sobre como ler o resultado — com a fonte normativa."
            className={BOTAO_NAV}
          >
            <svg aria-hidden="true" viewBox="0 0 24 24" className={ICONE_NAV}>
              <circle cx="12" cy="12" r="9" />
              <path d="M9.5 9.5a2.5 2.5 0 1 1 3.5 2.3c-.6.3-1 .9-1 1.6V14" />
              <path d="M12 17.5h.01" />
            </svg>
            <span>FROID Explica NR-1</span>
          </Link>
          {onLogout && (
            <button
              type="button"
              onClick={onLogout}
              title="Encerrar a sessão e voltar à tela de entrada."
              className={BOTAO_NAV}
            >
              <svg aria-hidden="true" viewBox="0 0 24 24" className={ICONE_NAV}>
                <path d="M15 4h3a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-3" />
                <path d="M10 8l-4 4 4 4" />
                <path d="M6 12h10" />
              </svg>
              <span>Sair</span>
            </button>
          )}
        </nav>
      </header>

      <div className="mx-auto grid w-full max-w-[104rem] items-start gap-4 px-3 xl:grid-cols-[minmax(0,1fr)_400px]">
      <main className="w-full min-w-0 px-5 py-8">
        {/* De quem e este cadastro, ao lado da indicacao da etapa.
            Aqui o nome vem do proprio formulario, e nao da organizacao ativa:
            no primeiro passo a organizacao ainda nao existe. Enquanto nada foi
            digitado nao se escreve nada. */}
        {(nomeFantasia.trim() || razaoSocial.trim()) && (
          <p className="mb-3 text-[11px] font-bold text-slate-300">
            {nomeFantasia.trim() || razaoSocial.trim()}
          </p>
        )}
        <nav aria-label="Etapas do cadastro" className="flex flex-wrap gap-2">
          {ETAPAS.map((titulo, i) => (
            <Passo
              key={titulo}
              numero={i + 1}
              atual={passo}
              titulo={titulo}
              onIr={irParaEtapa}
              bloqueio={bloqueioDaEtapa(i + 1)}
            />
          ))}
        </nav>

        {acessoCortado ? (
          <section className="mt-5 rounded-lg border border-amber-700 bg-amber-950/40 p-5">
            <p className="text-sm font-black text-amber-200">
              O acesso desta conta está suspenso pelo FROID.
            </p>
            <p className="mt-2 text-sm leading-6 text-amber-100">
              O que você preencheu até aqui está salvo — suspensão não apaga
              nada. Isto não é uma etapa do cadastro nem uma checagem do que
              você digitou: cadastro concluído passa a operar o módulo sozinho.
              É um corte feito manualmente sobre esta conta.
            </p>
            <p className="mt-3 text-sm leading-6 text-amber-100">
              Escreva para{" "}
              <a className="font-black text-amber-300 underline" href={`mailto:${CONTATO}`}>
                {CONTATO}
              </a>{" "}
              informando o CNPJ cadastrado. Restabelecido o acesso, volte a esta
              página e o cadastro continua de onde parou.
            </p>
          </section>
        ) : (
          erro && (
            <p className="mt-5 rounded-lg border border-red-800 bg-red-950/60 px-3 py-2 text-sm font-bold text-red-200">
              {erro}
            </p>
          )
        )}

        {passo === 1 && (
          <section className="mt-6">
            <h1 className="text-2xl font-black">Quem é a empresa contratante</h1>
            <p className="mt-2 max-w-2xl text-sm leading-6 text-slate-300">
              A avaliação é contratada pelo empregador e responde por um{" "}
              <Sigla nome="CNPJ" />. Pessoas diferentes da mesma empresa que se
              cadastrarem com este CNPJ passam a enxergar a mesma estrutura e as
              mesmas campanhas.
            </p>

            <div className="mt-5 grid gap-4 md:grid-cols-2">
              <Campo rotulo="Razão social" valor={razaoSocial} onChange={setRazaoSocial} obrigatorio />
              <Campo rotulo="Nome fantasia" valor={nomeFantasia} onChange={setNomeFantasia} />
              <Campo rotulo="CNPJ" valor={cnpj} onChange={setCnpj} obrigatorio placeholder="00.000.000/0001-00" />
              <Campo rotulo="Telefone" valor={telefone} onChange={setTelefone} />
              <Campo rotulo="Responsável pelo programa" valor={responsavel} onChange={setResponsavel} obrigatorio />
              <Campo rotulo="Cargo" valor={cargo} onChange={setCargo} placeholder="SESMT, RH, segurança do trabalho..." />
            </div>

            <div className="mt-5 rounded-lg border border-amber-800 bg-amber-950/40 p-4 text-xs leading-5 text-amber-100">
              <strong className="text-amber-200">O que este cadastro não dá acesso.</strong>{" "}
              A empresa contratante recebe resultados agregados por unidade e por
              dimensão. Não recebe resposta individual de trabalhador, não recebe
              prontuário e não recebe dado clínico — a separação é estrutural, e
              não uma configuração que se possa desligar depois.
            </div>

            <label className="mt-4 flex items-start gap-3 rounded-lg border border-slate-700 bg-slate-950 p-4">
              <input
                type="checkbox"
                checked={reconhece}
                onChange={(e) => setReconhece(e.target.checked)}
                className="mt-1 h-4 w-4"
              />
              <span className="text-xs leading-5 text-slate-300">
                Reconheço que a avaliação trata dados de trabalhadores de forma
                anônima e agregada, com base no{" "}
                <strong>cumprimento de obrigação legal</strong> (<Sigla
                  nome="LGPD"
                />
                , art. 7º, II, e art. 11, II, “a”) — e não no consentimento do
                trabalhador,
                que a relação de hierarquia comprometeria. Declaro estar de
                acordo com a{" "}
                {/* Só a privacidade: esta caixa é sobre tratamento de dados, e
                    os Termos de Uso aparecem logo abaixo, no bloco de
                    documentos, com versão e impressão digital. Citá-los aqui
                    duplicava o aceite e mandava para a página estática do site,
                    que não é o documento que o cadastro registra. */}
                <a
                  className="underline"
                  href="#/privacidade"
                  target="_blank"
                  rel="noreferrer"
                >
                  Política de Privacidade
                </a>
                .
              </span>
            </label>

            {/* Os documentos que a pessoa está de fato aceitando, cada um com
                versão e impressão digital, e cada um legível aqui mesmo.

                Até 25/08/2026 esta tela mostrava só o contrato e, ao lado do
                aceite, um link para froid.com.br/termos.html — a página
                ESTÁTICA do site. Depois que os termos se separaram, a pessoa
                passava a aceitar `terms_nr1` no envio e a ler outro documento
                na tela. Numa tela que produz efeito jurídico, mostrar documento
                diferente do que se aceita é o defeito que anula o aceite. */}
            {paraAceitar.length > 0 && (
              <div className="mt-4 rounded-lg border border-slate-700 bg-slate-950 p-4">
                <p className="text-xs font-black uppercase tracking-wide text-slate-400">
                  Documentos desta contratação
                </p>
                {paraAceitar.map(([chave, doc]) => (
                  <div key={chave} className="mt-3 border-t border-slate-800 pt-3 first:mt-2 first:border-0 first:pt-0">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <p className="text-xs font-black text-slate-200">{doc.title}</p>
                      <button
                        type="button"
                        onClick={() =>
                          setDocumentoAberto((atual) => (atual === chave ? "" : chave))
                        }
                        className="text-xs font-black text-cyan-300 underline"
                      >
                        {documentoAberto === chave ? "Fechar" : "Ler"}
                      </button>
                    </div>
                    <p className="mt-1 text-[11px] text-slate-500">
                      {doc.sections.length} cláusulas · versão {doc.version} ·
                      impressão digital {doc.sha256.slice(0, 12)}
                    </p>
                    {documentoAberto === chave && (
                      <div className="mt-3 max-h-80 overflow-y-auto rounded border border-slate-800 bg-slate-900 p-3">
                        {doc.sections.map((secao) => (
                          <div key={secao.heading} className="mb-3 last:mb-0">
                            <p className="text-[11px] font-black uppercase tracking-wide text-slate-400">
                              {secao.heading}
                            </p>
                            <p className="mt-1 text-xs leading-5 text-slate-300">{secao.body}</p>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                ))}
                <label className="mt-4 flex items-start gap-3 border-t border-slate-800 pt-3">
                  <input
                    type="checkbox"
                    checked={contratoAceito}
                    onChange={(e) => setContratoAceito(e.target.checked)}
                    className="mt-1 h-4 w-4"
                  />
                  <span className="text-xs leading-5 text-slate-300">
                    Li e aceito os documentos acima, em nome da pessoa jurídica
                    identificada, declarando possuir poderes para contratar.
                  </span>
                </label>
              </div>
            )}

            <div className="mt-5 flex flex-wrap items-center gap-3">
              <button
                type="button"
                disabled={salvando}
                onClick={salvarEmpresa}
                className="rounded-lg bg-amber-500 px-5 py-3 text-sm font-black text-amber-950 hover:bg-amber-400 disabled:opacity-60"
              >
                {salvando
                  ? "Salvando..."
                  : jaCadastrada
                    ? "Registrar aceite e continuar"
                    : "Continuar"}
              </button>
              {jaCadastrada && organizationId && (
                <button
                  type="button"
                  onClick={() => setPasso(2)}
                  className="rounded-lg border border-slate-600 px-4 py-3 text-sm font-black text-slate-200 hover:bg-slate-800"
                >
                  Ir direto aos estabelecimentos →
                </button>
              )}
            </div>
            {jaCadastrada && (
              <p className="mt-3 max-w-2xl text-xs leading-5 text-slate-400">
                Esta empresa já está cadastrada, e os campos acima vieram do que
                está gravado. Use <strong>“Ir direto aos estabelecimentos”</strong>{" "}
                para acrescentar uma filial ou corrigir um efetivo sem tocar no
                cadastro. O botão da esquerda salva de novo — e é ele que{" "}
                <strong>registra o aceite dos documentos</strong>, com a data e a
                impressão digital de hoje.
              </p>
            )}
          </section>
        )}

        {passo === 2 && (
          <section className="mt-6">
            <h1 className="text-2xl font-black">Estabelecimentos</h1>
            <p className="mt-2 max-w-2xl text-sm leading-6 text-slate-300">
              Estabelecimento é o endereço — a unidade que a{" "}
              <Sigla nome="NR-1" /> usa como recorte de resultado, e sobre a
              qual incide a base do contrato.{" "}
              <strong>Departamento no mesmo endereço não é estabelecimento</strong>;
              ele entra como setor no passo seguinte.
            </p>

            <div className="mt-5 grid gap-3 md:grid-cols-[1fr_140px_160px_auto]">
              <Campo rotulo="Nome" valor={novoSite.name} onChange={(v) => setNovoSite({ ...novoSite, name: v })} placeholder="Matriz, Filial Campinas..." />
              <Campo rotulo="Efetivo" valor={novoSite.headcount} onChange={(v) => setNovoSite({ ...novoSite, headcount: v })} tipo="number" />
              <Campo rotulo="Código interno" valor={novoSite.code} onChange={(v) => setNovoSite({ ...novoSite, code: v })} />
              <button
                type="button"
                disabled={salvando}
                onClick={() => criarUnidade("site", novoSite.name, novoSite.headcount, undefined, novoSite.code)}
                className="mt-5 h-10 rounded-lg bg-amber-500 px-4 text-sm font-black text-amber-950 hover:bg-amber-400 disabled:opacity-60"
              >
                Adicionar
              </button>
            </div>

            <ul className="mt-5 space-y-2">
              {estabelecimentos.map((site) => (
                <li key={site.unit_id} className="rounded-lg border border-slate-700 bg-slate-950 p-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-sm font-black">{site.name}</span>
                    <span className="text-xs text-slate-400">
                      {site.headcount} trabalhadores · {site.child_count} setor(es)
                    </span>
                    <button
                      type="button"
                      onClick={() => arquivar(site.unit_id)}
                      className="rounded-md border border-slate-600 px-2 py-1 text-[11px] font-bold text-slate-300"
                    >
                      Arquivar
                    </button>
                  </div>
                  {/* Correcao do efetivo sem arquivar. Fica sempre visivel:
                      o numero digitado no cadastro e a base do valor mensal,
                      e errar nele nao pode exigir refazer a estrutura. */}
                  <div className="mt-2 flex flex-wrap items-end gap-2">
                    <label className="block">
                      <span className="text-[11px] font-black text-slate-400">
                        Corrigir efetivo
                      </span>
                      <input
                        type="number"
                        min={1}
                        inputMode="numeric"
                        value={efetivoEditado[site.unit_id] ?? ""}
                        placeholder={String(site.headcount)}
                        onChange={(e) =>
                          setEfetivoEditado({ ...efetivoEditado, [site.unit_id]: e.target.value })
                        }
                        className="mt-1 block w-28 rounded-md border border-slate-700 bg-slate-900 px-2 py-1 text-sm text-slate-100"
                      />
                    </label>
                    <button
                      type="button"
                      disabled={salvando || !efetivoEditado[site.unit_id]}
                      onClick={() => corrigirEfetivo(site.unit_id, efetivoEditado[site.unit_id] ?? "")}
                      className="rounded-md border border-amber-600 px-3 py-1 text-xs font-black text-amber-200 disabled:opacity-50"
                    >
                      Salvar efetivo
                    </button>
                  </div>
                  {site.headcount <= 0 && (() => {
                    const somaSetores = setores
                      .filter((s) => s.parent_unit_id === site.unit_id)
                      .reduce((t, s) => t + s.headcount, 0);
                    return (
                      <p className="mt-2 text-xs leading-5 text-red-200">
                        <strong>Efetivo não informado.</strong> Sem o número de
                        trabalhadores deste estabelecimento o valor mensal não pode
                        ser calculado.
                        {somaSetores > 0 &&
                          ` Os setores dele somam ${somaSetores} pessoa(s): o efetivo do estabelecimento é pelo menos isso.`}
                      </p>
                    );
                  })()}
                  {site.headcount > 0 && avisoDeRecorte(site.headcount) && (
                    <p className="mt-2 text-xs leading-5 text-amber-200">
                      {avisoDeRecorte(site.headcount)}
                      {site.headcount < PISO_CAMPANHA && (
                        <>
                          {" "}Com menos de {PISO_CAMPANHA} trabalhadores nenhuma
                          campanha desta unidade produz resultado liberável — o
                          piso de anonimato é absoluto. O caminho é a{" "}
                          <strong>
                            <Sigla nome="AEP" />
                          </strong>
                          , obrigatória para toda organização com empregados e
                          que não depende de piso.
                        </>
                      )}{" "}
                      <Link className="font-black underline" to="/nr1/aep">
                        Abrir a AEP desta unidade
                      </Link>
                      .
                    </p>
                  )}
                </li>
              ))}
              {!estabelecimentos.length && (
                <li className="text-sm text-slate-400">Nenhum estabelecimento cadastrado.</li>
              )}
            </ul>

            <div className="mt-6 flex gap-3">
              <button type="button" onClick={() => setPasso(1)} className="rounded-lg border border-slate-600 px-4 py-2 text-sm font-black">
                Voltar
              </button>
              <button
                type="button"
                disabled={!estabelecimentos.length || !efetivoTotal}
                onClick={() => setPasso(3)}
                className="rounded-lg bg-amber-500 px-5 py-2 text-sm font-black text-amber-950 disabled:opacity-50"
              >
                Continuar
              </button>
            </div>
            {estabelecimentos.length > 0 && !efetivoTotal && (
              <p className="mt-2 text-xs text-red-200">
                Para continuar, informe o efetivo de pelo menos um estabelecimento.
              </p>
            )}
          </section>
        )}

        {passo === 3 && (
          <section className="mt-6">
            <h1 className="text-2xl font-black">Setores</h1>
            <p className="mt-2 max-w-2xl text-sm leading-6 text-slate-300">
              O setor define o recorte que pode aparecer no relatório. Abaixo de{" "}
              <strong>{PISO_RECORTE} pessoas</strong> o setor não ganha recorte
              próprio — não por falha, mas porque é assim que o anonimato de quem
              respondeu se sustenta. As pessoas continuam respondendo e contando
              para o resultado da empresa; o que não sai é o retrato daquele
              setor isolado.
            </p>

            <div className="mt-5 grid gap-3 md:grid-cols-[180px_1fr_120px_auto]">
              <label className="block">
                <span className="text-xs font-black text-slate-300">Estabelecimento<span className="ml-1 text-red-300">*</span></span>
                <select
                  value={novoSetor.parent}
                  onChange={(e) => setNovoSetor({ ...novoSetor, parent: e.target.value })}
                  className="mt-1 w-full rounded-md border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100"
                >
                  <option value="">Selecione</option>
                  {estabelecimentos.map((s) => (
                    <option key={s.unit_id} value={s.unit_id}>{s.name}</option>
                  ))}
                </select>
              </label>
              <Campo rotulo="Nome do setor" valor={novoSetor.name} onChange={(v) => setNovoSetor({ ...novoSetor, name: v })} placeholder="Operações, Comercial..." />
              <Campo rotulo="Efetivo" valor={novoSetor.headcount} onChange={(v) => setNovoSetor({ ...novoSetor, headcount: v })} tipo="number" />
              <button
                type="button"
                disabled={salvando || !novoSetor.parent}
                onClick={() => criarUnidade("sector", novoSetor.name, novoSetor.headcount, novoSetor.parent)}
                className="mt-5 h-10 rounded-lg bg-amber-500 px-4 text-sm font-black text-amber-950 disabled:opacity-50"
              >
                Adicionar
              </button>
            </div>

            <div className="mt-5 space-y-4">
              {estabelecimentos.map((site) => {
                const meus = setores.filter((s) => s.parent_unit_id === site.unit_id);
                const somaSetores = meus.reduce((t, s) => t + s.headcount, 0);
                // Os setores que não alcançam o piso de anonimato, e quanto
                // somariam juntos. É a informação que decide o que fazer: se a
                // soma passa do piso, agrupar resolve; se não passa, agrupar
                // entre eles não resolve e insistir só adia a descoberta.
                const pequenos = meus.filter(
                  (s) => s.headcount > 0 && s.headcount < PISO_RECORTE,
                );
                const somaPequenos = pequenos.reduce((t, s) => t + s.headcount, 0);
                const maiorDoSite = meus.reduce(
                  (maior, s) => (s.headcount > (maior?.headcount ?? 0) ? s : maior),
                  null as (typeof meus)[number] | null,
                );
                return (
                  <div key={site.unit_id} className="rounded-lg border border-slate-700 bg-slate-950 p-3">
                    <p className="text-sm font-black">{site.name}</p>
                    <ul className="mt-2 space-y-1">
                      {meus.map((setor) => (
                        <li key={setor.unit_id} className="flex items-center justify-between gap-2 text-sm">
                          <span className="text-slate-200">
                            {setor.name}
                            {setor.headcount > 0 && setor.headcount < PISO_RECORTE && (
                              <span className="ml-2 rounded bg-amber-950 px-1.5 py-0.5 text-[10px] font-black uppercase tracking-wide text-amber-300">
                                sem recorte próprio
                              </span>
                            )}
                          </span>
                          <span className="text-xs text-slate-400">{setor.headcount}</span>
                          <button
                            type="button"
                            onClick={() => arquivar(setor.unit_id)}
                            className="rounded-md border border-slate-600 px-2 py-0.5 text-[11px] font-bold text-slate-300"
                          >
                            Arquivar
                          </button>
                        </li>
                      ))}
                      {!meus.length && <li className="text-xs text-slate-500">Sem setores.</li>}
                    </ul>

                    {/* Dito no cadastro, e não no fim da coleta.
                        Um setor de 4 pessoas nunca vai publicar recorte, e
                        descobrir isso com o painel aberto na frente do cliente
                        é a pior hora possível. Aqui ainda dá para redesenhar a
                        estrutura, que é a única coisa que resolve. */}
                    {pequenos.length > 0 && (
                      <div className="mt-3 rounded border border-amber-900 bg-amber-950/40 p-3 text-xs leading-5 text-amber-100">
                        <p className="font-black text-amber-200">
                          {pequenos.length === 1
                            ? "1 setor abaixo do piso de anonimato"
                            : `${pequenos.length} setores abaixo do piso de anonimato`}
                        </p>
                        <p className="mt-1">
                          {pequenos
                            .map((s) => `${s.name} (${s.headcount})`)
                            .join(", ")}{" "}
                          — abaixo de {PISO_RECORTE} pessoas nenhum deles publica
                          retrato próprio, por mais que respondam.
                        </p>
                        {pequenos.length > 1 && somaPequenos >= PISO_RECORTE ? (
                          <p className="mt-2">
                            Somados, chegam a <strong>{somaPequenos}</strong> — o
                            bastante para um recorte. Se essas pessoas fizerem
                            trabalho semelhante, cadastre-as como{" "}
                            <strong>um único setor</strong> (arquive os pequenos e
                            crie o agrupado) e o relatório passa a falar delas.
                          </p>
                        ) : pequenos.length > 1 ? (
                          <p className="mt-2">
                            Mesmo somados chegam a apenas{" "}
                            <strong>{somaPequenos}</strong>, ainda abaixo de{" "}
                            {PISO_RECORTE}. Agrupá-los entre si não resolve
                            {maiorDoSite && maiorDoSite.headcount >= PISO_RECORTE
                              ? `; o caminho é incorporá-los a “${maiorDoSite.name}”, se o trabalho for compatível.`
                              : "; neste tamanho o recorte por setor não existe, e o retrato sai no nível do estabelecimento."}
                          </p>
                        ) : (
                          <p className="mt-2">
                            Para ganhar recorte próprio ele precisaria de{" "}
                            {PISO_RECORTE - pequenos[0].headcount} pessoa(s) a
                            mais. A alternativa é agrupá-lo a um setor vizinho de
                            trabalho semelhante
                            {maiorDoSite && maiorDoSite.unit_id !== pequenos[0].unit_id
                              ? ` — “${maiorDoSite.name}”, por exemplo.`
                              : "."}
                          </p>
                        )}
                        {/* A ressalva que impede o conselho de virar defeito.
                            A NR-1 avalia condição de trabalho, e a coorte só
                            significa alguma coisa se as pessoas dentro dela
                            estiverem expostas ao mesmo. Juntar a limpeza com o
                            call center para "chegar a dez" produz uma média que
                            não descreve nenhum dos dois — e o risco do grupo
                            menor desaparece dentro do maior, que é exatamente o
                            oposto do que o agrupamento deveria conseguir. */}
                        <p className="mt-2 text-amber-100/75">
                          Agrupe apenas quem faz trabalho semelhante, sob as
                          mesmas condições e a mesma chefia. Juntar setores
                          diferentes só para alcançar o piso produz uma média que
                          não descreve nenhum dos dois, e some com o risco do
                          grupo menor dentro do maior.
                        </p>
                      </div>
                    )}
                    {/* A soma dos setores não precisa bater com o efetivo do
                        estabelecimento — há quem não pertença a nenhum setor
                        mapeado. Mas divergência grande costuma ser digitação, e
                        é melhor descobrir aqui do que na campanha. */}
                    {site.headcount > 0 && somaSetores > site.headcount && (
                      <p className="mt-2 text-xs text-amber-200">
                        A soma dos setores ({somaSetores}) passou do efetivo do
                        estabelecimento ({site.headcount}). Confira os números.
                      </p>
                    )}
                  </div>
                );
              })}
            </div>

            <div className="mt-6 flex gap-3">
              <button type="button" onClick={() => setPasso(2)} className="rounded-lg border border-slate-600 px-4 py-2 text-sm font-black">
                Voltar
              </button>
              <button
                type="button"
                disabled={!efetivoTotal}
                onClick={() => setPasso(4)}
                className="rounded-lg bg-amber-500 px-5 py-2 text-sm font-black text-amber-950 disabled:opacity-50"
              >
                Continuar
              </button>
            </div>
            {/* O passo 3 tambem e alcancavel pelos indicadores do topo (que
                so exigem um estabelecimento), entao a trava do passo 2 nao
                basta sozinha. */}
            {!efetivoTotal && (
              <p className="mt-2 text-xs text-red-200">
                O efetivo total está em 0. Volte em{" "}
                <button type="button" className="font-black underline" onClick={() => setPasso(2)}>
                  Estabelecimentos
                </button>{" "}
                e informe quantos trabalhadores cada um tem — o efetivo dos setores
                não entra no cálculo do valor.
              </p>
            )}
          </section>
        )}

        {passo === 4 && (
          <section className="mt-6 space-y-4">
            <h1 className="text-2xl font-black">Grupos por função</h1>
            <p className="text-xs font-black uppercase tracking-wide text-slate-400">
              Etapa opcional
            </p>
            <FuncoesLideranca
              organizationId={organizationId}
              estabelecimentos={estabelecimentos}
              onAlterou={() => void carregarUnidades()}
            />
            <div className="flex gap-3">
              <button type="button" onClick={() => setPasso(3)} className="rounded-lg border border-slate-600 px-4 py-2 text-sm font-black">
                Voltar
              </button>
              <button
                type="button"
                disabled={!efetivoTotal}
                onClick={() => setPasso(5)}
                className="rounded-lg bg-amber-500 px-5 py-2 text-sm font-black text-amber-950 disabled:opacity-50"
              >
                Continuar
              </button>
            </div>
          </section>
        )}

        {passo === 5 && (
          <section className="mt-6 space-y-4">
            <h1 className="text-2xl font-black">Valor mensal</h1>
            <p className="max-w-3xl text-sm text-slate-300">
              Calculado sobre a estrutura que você acabou de cadastrar:{" "}
              <strong>{efetivoTotal}</strong> trabalhador(es) em{" "}
              <strong>{estabelecimentos.length}</strong> estabelecimento(s). A base
              é por estabelecimento, e as faixas incidem sobre o efetivo total.
            </p>

            {erroDoValor && (
              <div className="rounded-lg border border-red-800 bg-red-950/60 p-4 text-sm text-red-100">
                <p className="font-black">Não foi possível calcular o valor.</p>
                <p className="mt-1">{erroDoValor}</p>
                {/* Sem valor nao ha o que confirmar. Seguir sem ele deixaria a
                    empresa contratar sem ter visto preco, que e o defeito que
                    esta etapa existe para impedir. */}
                <button
                  type="button"
                  onClick={() => void carregarValor()}
                  className="mt-3 rounded-lg border border-red-700 px-4 py-2 text-xs font-black text-red-100 hover:bg-red-900"
                >
                  Tentar de novo
                </button>
              </div>
            )}

            {faltaParaCalcular && (
              <div className="rounded-lg border border-amber-800 bg-amber-950/50 p-4 text-sm text-amber-100">
                <p className="font-black">Ainda não dá para calcular o valor.</p>
                <p className="mt-1">{faltaParaCalcular}</p>
                <button
                  type="button"
                  onClick={() => setPasso(organizationId ? 2 : 1)}
                  className="mt-3 rounded-lg bg-amber-500 px-4 py-2 text-xs font-black text-amber-950"
                >
                  {organizationId ? "Informar o efetivo nos estabelecimentos" : "Voltar ao cadastro"}
                </button>
              </div>
            )}

            {!faltaParaCalcular && !valor && !erroDoValor && (
              <p className="text-sm text-slate-400">Calculando…</p>
            )}

            {valor && (
              <>
                <div className="flex flex-wrap gap-8 rounded-xl border border-slate-800 bg-slate-900/70 p-5">
                  <div>
                    <p className="text-[11px] font-black uppercase tracking-wide text-slate-400">
                      Valor mensal estimado
                    </p>
                    <p className="mt-1 text-3xl font-black text-cyan-300">
                      {valor.monthlyTotalLabel}
                    </p>
                  </div>
                  <div>
                    <p className="text-[11px] font-black uppercase tracking-wide text-slate-400">
                      Por trabalhador / mês
                    </p>
                    <p className="mt-1 text-3xl font-black text-slate-100">
                      {valor.perWorkerMonthLabel}
                    </p>
                  </div>
                </div>

                {/* A memoria de calculo. Sem ela o total obriga a confiar, e a
                    primeira pergunta de qualquer comprador e de onde saiu. */}
                {tabelaDePreco && (
                  <div className="overflow-x-auto rounded-xl border border-slate-800 bg-slate-900/70 p-5">
                    <p className="text-sm font-black text-white">Como esse valor se forma</p>
                    <table className="mt-3 w-full text-sm text-slate-300">
                      <tbody>
                        <tr className="border-b border-slate-800">
                          <td className="py-2">
                            Base da plataforma — {estabelecimentos.length} ×{" "}
                            {tabelaDePreco.baseEstablishmentLabel}
                          </td>
                          {/* O rotulo vem do SERVIDOR. `toLocaleString` separa
                              "R$" do numero com espaco nao separavel (U+00A0) e
                              o rotulo do servidor usa espaco comum: as duas
                              convencoes apareciam na mesma tabela, uma embaixo
                              da outra. */}
                          <td className="py-2 text-right font-mono">
                            {valor.baseSubtotalLabel}
                          </td>
                        </tr>
                        {valor.tierBreakdown
                          .filter((faixa) => faixa.workersInTier > 0)
                          .map((faixa) => {
                            const regra = tabelaDePreco.tiers.find(
                              (f) => f.order === faixa.order,
                            );
                            return (
                              <tr key={faixa.order} className="border-b border-slate-800">
                                <td className="py-2">
                                  Faixa {faixa.order} — {faixa.workersInTier}{" "}
                                  trabalhador(es) a {regra?.workerPriceLabel}
                                </td>
                                <td className="py-2 text-right font-mono">
                                  {faixa.subtotalLabel}
                                </td>
                              </tr>
                            );
                          })}
                        <tr>
                          <td className="py-2 font-black text-white">Total mensal</td>
                          <td className="py-2 text-right font-mono font-black text-white">
                            {valor.monthlyTotalLabel}
                          </td>
                        </tr>
                      </tbody>
                    </table>
                    <p className="mt-3 break-all text-[11px] text-slate-500">
                      Tabela {valor.pricingTable.code} v{valor.pricingTable.version} ·
                      SHA-256 {valor.pricingTable.sha256.slice(0, 16)}…
                    </p>
                  </div>
                )}

                {/* Leitura de Governança: só aparece quando a estrutura
                    cadastrada a sustenta; o valor vem do servidor. */}
                {governanca?.adicional && (
                  <div className="rounded-xl border border-cyan-800 bg-cyan-950/30 p-5">
                    <label className="flex items-start gap-3 text-sm text-slate-200">
                      <input
                        type="checkbox"
                        className="mt-1"
                        checked={contratarGovernanca}
                        onChange={(e) => setContratarGovernanca(e.target.checked)}
                      />
                      <span>
                        Quero contratar a <strong>{governanca.nome}</strong>: a
                        avaliação por grupos de função, atravessando os
                        estabelecimentos. Para{" "}
                        {governanca.adicional.grupos === 1
                          ? "1 grupo lido por função"
                          : `${governanca.adicional.grupos} grupos lidos por função`}
                        , adicional de{" "}
                        <strong>{governanca.adicional.monthlyAddonLabel}</strong> por
                        mês; total com o adicional:{" "}
                        <strong>{governanca.adicional.monthlyTotalWithAddonLabel}</strong>.
                        Implantação de{" "}
                        <strong>{governanca.adicional.setupLabel}</strong>, cobrada uma
                        única vez, na entrega do primeiro relatório.
                      </span>
                    </label>
                    <p className="mt-2 text-xs leading-5 text-slate-400">
                      Opcional. Não é necessário para cumprir a NR-1: a avaliação
                      por estabelecimento e setor atende à norma sozinha. O valor
                      sobe com o número de grupos lidos por função.
                    </p>
                  </div>
                )}
                {governanca && !governanca.adicional && governanca.funcoes.length > 0 && governanca.motivo && (
                  <p className="text-xs text-slate-400">
                    Leitura de Governança indisponível para esta estrutura:{" "}
                    {governanca.motivo}.
                  </p>
                )}

                <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
                  <label className="flex items-start gap-3 text-sm text-slate-200">
                    {/* Nunca pre-marcada: aceite pre-marcado descreve um ato
                        que nao aconteceu. */}
                    <input
                      type="checkbox"
                      className="mt-1"
                      checked={valorConfirmado}
                      onChange={(e) => setValorConfirmado(e.target.checked)}
                    />
                    <span>
                      Confirmo o valor mensal de{" "}
                      <strong>{valor.monthlyTotalLabel}</strong> para{" "}
                      {efetivoTotal} trabalhador(es) em {estabelecimentos.length}{" "}
                      estabelecimento(s), calculado pela tabela{" "}
                      {valor.pricingTable.code} v{valor.pricingTable.version}
                      {contratarGovernanca && governanca?.adicional ? (
                        <>
                          , acrescido de{" "}
                          <strong>{governanca.adicional.monthlyAddonLabel}</strong> da{" "}
                          {governanca.nome} (total de{" "}
                          <strong>{governanca.adicional.monthlyTotalWithAddonLabel}</strong>),
                          com implantação de{" "}
                          <strong>{governanca.adicional.setupLabel}</strong> na entrega do
                          primeiro relatório
                        </>
                      ) : null}
                      .
                    </span>
                  </label>
                  <p className="mt-3 text-xs leading-5 text-slate-400">
                    O valor confirmado é registrado junto do aceite do contrato, com a
                    versão e a impressão digital da tabela que o produziu. Alteração
                    relevante de efetivo, estabelecimentos ou escopo enseja revisão
                    comercial para ciclo futuro, mediante comunicação e aceite
                    (cláusula 13.2). O contrato pode ser denunciado por qualquer das
                    partes com aviso de 60 dias, e o ciclo em curso se conclui
                    (cláusulas 14.6 e 14.7).
                  </p>
                </div>
              </>
            )}

            <div className="flex flex-wrap gap-3">
              <button
                type="button"
                onClick={() => setPasso(4)}
                className="rounded-lg border border-slate-600 px-4 py-2 text-sm font-black"
              >
                Voltar
              </button>
              <button
                type="button"
                disabled={!valor || !valorConfirmado || confirmandoValor}
                onClick={() => void confirmarValor()}
                className="rounded-lg bg-amber-500 px-5 py-2 text-sm font-black text-amber-950 disabled:cursor-not-allowed disabled:bg-slate-700 disabled:text-slate-400"
              >
                {confirmandoValor ? "Registrando…" : "Confirmar valor e continuar"}
              </button>
            </div>
          </section>
        )}

        {passo === 6 && (
          <section className="mt-6">
            <h1 className="text-2xl font-black">Estrutura registrada</h1>
            <div className="mt-4 rounded-lg border border-slate-700 bg-slate-950 p-4">
              <p className="text-sm font-black text-slate-200">
                {razaoSocial || "Empresa"} — {estabelecimentos.length} estabelecimento(s),{" "}
                {setores.length} setor(es)
              </p>
              <p className="mt-1 text-xs text-slate-400">
                Efetivo somado: {efetivoTotal} trabalhadores
              </p>
            </div>

            {caminho === "aep" && (
              <div className="mt-5 rounded-lg border border-cyan-800 bg-cyan-950/40 p-4">
                <p className="text-sm font-black text-cyan-200">
                  O caminho desta empresa é a <Sigla nome="AEP" />, e não a
                  campanha
                </p>
                <p className="mt-2 text-xs leading-5 text-cyan-100">
                  Com {efetivoTotal} trabalhadores nenhuma campanha produz
                  resultado liberável — e isso não depende de adesão. O piso de{" "}
                  {PISO_CAMPANHA} respostas protege o anonimato e é absoluto:
                  numa coorte menor que isso, saber a média já é quase saber quem
                  respondeu o quê. Um trabalhador que suspeita disso responde o
                  que é seguro, não o que é verdade, e a empresa paga por um
                  retrato que não corresponde à realidade.
                </p>
                <p className="mt-2 text-xs leading-5 text-cyan-100">
                  Isso não reduz a sua conformidade em nada. A{" "}
                  <strong>Avaliação Ergonômica Preliminar</strong> é obrigatória
                  para toda organização com empregados — inclusive as
                  microempresas e empresas de pequeno porte dispensadas do{" "}
                  <Sigla nome="PGR" /> — e não depende de piso de respondentes.
                  Para um grupo deste tamanho o Guia do <Sigla nome="MTE" />{" "}
                  indica justamente diálogo com os
                  trabalhadores e observação da atividade em vez de formulário, e
                  é isso que a AEP registra, com o método nomeado em cada
                  evidência.
                </p>
                <Link
                  to="/nr1/aep"
                  className="mt-4 inline-block rounded-lg bg-cyan-500 px-5 py-2.5 text-sm font-black text-cyan-950 hover:bg-cyan-400"
                >
                  Abrir a AEP desta empresa
                </Link>
              </div>
            )}

            {caminho === "censo" && (
              <div className="mt-5 rounded-lg border border-amber-800 bg-amber-950/40 p-4">
                <p className="text-sm font-black text-amber-200">
                  Com {efetivoTotal} trabalhadores, a campanha exige censo
                </p>
                <p className="mt-2 text-xs leading-5 text-amber-100">
                  São dois pisos. O de anonimato pede {PISO_CAMPANHA} respostas.
                  O de representatividade pede a amostra que fala pelo efetivo — e
                  abaixo de 98 pessoas essa amostra alcança o quadro inteiro:{" "}
                  {exigidoNaCampanha(efetivoTotal)} de {efetivoTotal}. Como
                  responder é voluntário, uma única recusa suspende o inventário.
                </p>
                <p className="mt-2 text-xs leading-5 text-amber-100">
                  A campanha continua disponível, e vale se a adesão for
                  garantida. Mas a{" "}
                  <strong>
                    <Sigla nome="AEP" />
                  </strong>{" "}
                  não depende de piso, é
                  obrigatória de todo modo e pode correr em paralelo — comece por
                  ela para não ficar sem documento se a coleta não fechar.
                </p>
                <div className="mt-4 flex flex-wrap gap-3">
                  <Link
                    to="/nr1/aep"
                    className="rounded-lg bg-cyan-500 px-5 py-2.5 text-sm font-black text-cyan-950 hover:bg-cyan-400"
                  >
                    Abrir a AEP desta empresa
                  </Link>
                  <Link
                    className="rounded-lg border border-amber-700 px-4 py-2.5 text-sm font-black text-amber-200 hover:bg-amber-900/40"
                    to="/nr1/campanha"
                  >
                    Criar a campanha mesmo assim
                  </Link>
                </div>
              </div>
            )}

            {/* Esta caixa dizia "o que FALTA antes da primeira campanha" e
                terminava num endereço de e-mail. Duas coisas erradas ao mesmo
                tempo: nada faltava — a estrutura estava completa e o cadastro,
                concluído —, e os quatro itens listados não são pendências, são
                os campos da tela seguinte. Quem lia entendia que havia sido
                barrado, e a única saída oferecida era escrever para o
                fornecedor e esperar. Um cadastro que termina pedindo para o
                cliente mandar um e-mail não terminou. */}
            {caminho === "campanha" && (
              <div className="mt-5 rounded-lg border border-emerald-800 bg-emerald-950/40 p-4">
                <p className="text-sm font-black text-emerald-200">
                  Estrutura completa. A próxima tela cria a campanha.
                </p>
                <p className="mt-2 text-xs leading-5 text-emerald-100">
                  Com {efetivoTotal} trabalhadores, a campanha da organização
                  inteira publica com{" "}
                  <strong>
                    {exigidoNaCampanha(efetivoTotal)} respostas substantivas
                  </strong>
                  . É lá que se informa, tudo na mesma página:
                </p>
                <ul className="mt-2 space-y-1 text-xs leading-5 text-emerald-100">
                  <li>
                    • <strong>Canal de apoio ao trabalhador</strong> — nome e
                    como acessar. É o único campo que o banco de dados exige
                    para deixar a coleta abrir: perguntar a alguém como ele está
                    sem ter para onde encaminhá-lo é pior do que não perguntar.
                  </li>
                  <li>
                    • <strong>Janela de coleta</strong> — quando abre e quando
                    fecha — e o <strong>aviso de finalidade</strong> que os
                    trabalhadores leem antes da primeira pergunta.
                  </li>
                  <li>
                    • <strong>Efetivo do período de referência</strong> — vem
                    preenchido com os {efetivoTotal} desta estrutura e pode ser
                    corrigido.
                  </li>
                </ul>
                <p className="mt-3 text-xs leading-5 text-emerald-100/80">
                  A gradação sai pelos critérios padrão FROID, ancorados na{" "}
                  <Sigla nome="NR-1" curta /> e no Guia do{" "}
                  <Sigla nome="MTE" curta />, e o inventário já é válido assim.
                  Alinhá-los à matriz que a empresa usa no resto do{" "}
                  <Sigla nome="PGR" /> é opcional e se faz depois, sem refazer
                  nada.
                </p>
                {/* "Criar a primeira campanha" era mentira a partir da
                    segunda: esta tela nao consulta campanhas — ela e o cadastro
                    da estrutura — e a empresa volta aqui para acrescentar filial
                    ou corrigir efetivo muito depois de ter campanha rodando.
                    Buscar o estado so para escolher o rotulo acrescentaria uma
                    requisicao e um modo de falha a uma tela que nao precisa de
                    nenhum dos dois. O rotulo neutro e verdadeiro nos dois casos. */}
                <Link
                  to="/nr1/campanha"
                  className="mt-4 inline-block rounded-lg bg-emerald-500 px-5 py-2.5 text-sm font-black text-emerald-950 hover:bg-emerald-400"
                >
                  Ir para Campanha e convites
                </Link>
              </div>
            )}

            {/* A AEP nao e alternativa da campanha: e o documento que a recebe.
                O MTE e explicito que questionario nao comprova gestao de risco
                isoladamente — ele caracteriza a exposicao e entra como insumo. */}
            {caminho !== "aep" && (
              <p className="mt-3 text-xs leading-5 text-slate-400">
                Em qualquer porte a{" "}
                <Link className="underline" to="/nr1/aep">
                  <Sigla nome="AEP" />
                </Link>{" "}
                continua obrigatória: o questionário caracteriza a exposição, não
                comprova sozinho a gestão do risco.
              </p>
            )}

            <div className="mt-6 flex flex-wrap gap-3">
              <button type="button" onClick={() => setPasso(4)} className="rounded-lg border border-slate-600 px-4 py-2 text-sm font-black">
                Ajustar estrutura
              </button>
              <Link
                to={caminho === "aep" ? "/nr1/aep" : "/nr1"}
                className="rounded-lg bg-amber-500 px-5 py-2 text-sm font-black text-amber-950"
              >
                {caminho === "aep" ? "Ir para a AEP" : "Ir para o painel NR-1"}
              </Link>
            </div>

            <GlossarioDeSiglas
              termos={["NR-1", "PGR", "AEP", "MTE", "LGPD", "CNPJ"]}
            />
          </section>
        )}
      </main>
      <Nr1ExplicaPainel
        organizationId={organizationId}
        verbeteSugerido={passo === 5 || !efetivoTotal ? "valor-nao-calcula" : "setor-pequeno"}
        contexto="Estrutura da empresa"
      />
      </div>
    </div>
  );
};

export default Nr1CompanyOnboarding;
