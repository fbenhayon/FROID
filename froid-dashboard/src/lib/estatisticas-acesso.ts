// Estatísticas das telas de entrada do painel (Umami), 15/12/2026, pedido do
// dono: saber quantas pessoas abrem o login e o cadastro.
//
// O script do Umami NÃO é carregado no painel, de propósito. Ele manda a URL
// inteira a cada troca de tela, e aqui a URL carrega token de convite, código
// de paciente e de sessão. Este módulo só envia nomes fixos, escritos abaixo, e
// só a tela de acesso do profissional (LoginPage) o chama. Nada de e-mail, nome
// ou endereço digitado; telas de paciente, avaliação e convite ficam de fora.

const SITE_ID = "6cef44aa-9289-40fa-bdf1-d1338f19554d";
const COLETA = "/umami/api/send";
const DOMINIOS = ["www.froid.com.br", "froid.com.br"];

export type TelaDeAcesso = "login" | "cadastro";
export type EventoDeAcesso = "app-aba-criar-acesso" | "app-cadastro-email-enviado";

const TELAS: Record<TelaDeAcesso, { url: string; title: string }> = {
  login: { url: "/app/login", title: "FROID | Login" },
  cadastro: { url: "/app/cadastro", title: "FROID | Cadastro" },
};

/**
 * Em que tela a pessoa chegou.
 *
 * /cadastro e /login mostram a MESMA LoginPage a quem não entrou, então o
 * componente sozinho não sabe por qual dos dois links ela veio: quem diz é a
 * rota. Sem isto, todo clique em "Cadastrar no FROID" contaria como login.
 */
export function telaDeAcesso(hash: string, modo: "entrar" | "criar"): TelaDeAcesso {
  return modo === "criar" || /^#\/access\/register(?:[/?]|$)/.test(hash)
    ? "cadastro"
    : "login";
}

function enviar(tela: TelaDeAcesso, evento?: EventoDeAcesso): void {
  try {
    if (!DOMINIOS.includes(window.location.hostname)) return;
    // A mesma chave que o script do site respeita para não contar a si próprio.
    if (window.localStorage.getItem("umami.disabled")) return;
    void fetch(COLETA, {
      method: "POST",
      keepalive: true,
      credentials: "omit",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        type: "event",
        payload: {
          website: SITE_ID,
          hostname: window.location.hostname,
          language: window.navigator.language,
          screen: `${window.screen.width}x${window.screen.height}`,
          referrer: "",
          ...TELAS[tela],
          ...(evento ? { name: evento } : {}),
        },
      }),
    }).catch(() => undefined);
  } catch {
    // Estatística nunca pode impedir alguém de entrar.
  }
}

const INTERVALO_MS = 5_000;
let ultima: { tela: TelaDeAcesso; quando: number } | null = null;

/** Conta a abertura da tela. Ao sair da conta o React monta o login duas vezes
 *  seguidas (na rota antiga e em /login); a repetição imediata não conta. */
export function medirTelaDeAcesso(tela: TelaDeAcesso): void {
  const agora = Date.now();
  if (ultima && ultima.tela === tela && agora - ultima.quando < INTERVALO_MS) return;
  ultima = { tela, quando: agora };
  enviar(tela);
}

export function medirEventoDeAcesso(evento: EventoDeAcesso): void {
  enviar("cadastro", evento);
}
