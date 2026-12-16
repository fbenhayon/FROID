import { HashRouter, Routes, Route, Navigate } from "react-router-dom";
import { AvisoSemSaldo } from "./components/AvisoSemSaldo";
import { lazy, Suspense, useEffect, useMemo, useState, type ReactNode } from "react";
import { AgendaReminderBanner } from "./components/panels/AgendaReminderBanner";
import { LoginPage } from "./pages/LoginPage";
import { apiUrl } from "./lib/api";
import { rememberProfessionalEmail } from "./lib/professional-prompts";
import {
  clearProductChoice,
  bloqueadoPorSaldo,
  contaTemProduto,
  defaultAuthenticatedPath,
  HOME_CLINICO,
  homeDoProduto,
  needsProductChoice,
  onboardingRequired,
  produtoQuePodeSerAcrescentado,
  readProductChoice,
  saveProductChoice,
  type FroidProduct,
} from "./lib/product-choice";

const Dashboard = lazy(() => import("./pages/Dashboard").then((module) => ({ default: module.Dashboard })));
const ProfessionalDashboardSummary = lazy(() => import("./pages/ProfessionalDashboardSummary").then((module) => ({ default: module.ProfessionalDashboardSummary })));
const LiveSession = lazy(() => import("./pages/LiveSession").then((module) => ({ default: module.LiveSession })));
const History = lazy(() => import("./pages/History").then((module) => ({ default: module.History })));
const Settings = lazy(() => import("./pages/Settings").then((module) => ({ default: module.Settings })));
const PsiqueCompraConfirmacaoPage = lazy(() => import("./pages/PsiqueCompraConfirmacao").then((module) => ({ default: module.PsiqueCompraConfirmacaoPage })));
const PsiqueCompraCanceladaPage = lazy(() => import("./pages/PsiqueCompraConfirmacao").then((module) => ({ default: module.PsiqueCompraCanceladaPage })));
const ClinicManagement = lazy(() => import("./pages/ClinicManagement").then((module) => ({ default: module.ClinicManagement })));
const AgendaDaClinica = lazy(() => import("./pages/AgendaDaClinica").then((module) => ({ default: module.AgendaDaClinica })));
const EntrarNaClinicaPage = lazy(() => import("./pages/EntrarNaClinica").then((module) => ({ default: module.EntrarNaClinicaPage })));
const EntrarComoProfissionalPage = lazy(() => import("./pages/EntrarNaClinica").then((module) => ({ default: module.EntrarComoProfissionalPage })));
const EntrarComoSupervisorPage = lazy(() => import("./pages/EntrarNaClinica").then((module) => ({ default: module.EntrarComoSupervisorPage })));
const EntrarComoAdministradorPage = lazy(() => import("./pages/EntrarNaClinica").then((module) => ({ default: module.EntrarComoAdministradorPage })));
const AdminDashboard = lazy(() => import("./pages/AdminDashboard").then((module) => ({ default: module.AdminDashboard })));
const AdminProfessionalDetail = lazy(() => import("./pages/AdminProfessionalDetail").then((module) => ({ default: module.AdminProfessionalDetail })));
const AdminPatientDetail = lazy(() => import("./pages/AdminPatientDetail").then((module) => ({ default: module.AdminPatientDetail })));
const SessionReport = lazy(() => import("./pages/SessionReport").then((module) => ({ default: module.SessionReport })));
const PatientDetail = lazy(() => import("./pages/PatientDetail").then((module) => ({ default: module.PatientDetail })));
const NewPatient = lazy(() => import("./pages/NewPatient").then((module) => ({ default: module.NewPatient })));
const ProfessionalOnboarding = lazy(() => import("./pages/ProfessionalOnboarding").then((module) => ({ default: module.ProfessionalOnboarding })));
const ProductChoice = lazy(() => import("./pages/ProductChoice").then((module) => ({ default: module.ProductChoice })));
const VerifyEmailPage = lazy(() => import("./pages/AccountAccessPages").then((module) => ({ default: module.VerifyEmailPage })));
const PasswordResetPage = lazy(() => import("./pages/AccountAccessPages").then((module) => ({ default: module.PasswordResetPage })));
const Nr1CompanyOnboarding = lazy(() => import("./pages/Nr1CompanyOnboarding").then((module) => ({ default: module.Nr1CompanyOnboarding })));
const PatientInvitePage = lazy(() => import("./pages/PatientInvitePage").then((module) => ({ default: module.PatientInvitePage })));
const PatientSessionPage = lazy(() => import("./pages/PatientSessionPage").then((module) => ({ default: module.PatientSessionPage })));
const PatientPortalPage = lazy(() => import("./pages/PatientPortalPage").then((module) => ({ default: module.PatientPortalPage })));
const PatientPasswordResetPage = lazy(() => import("./pages/PatientPasswordResetPage").then((module) => ({ default: module.PatientPasswordResetPage })));
const PrivacyRequests = lazy(() => import("./pages/PrivacyRequests").then((module) => ({ default: module.PrivacyRequests })));
const PrivacyPage = lazy(() => import("./pages/LegalPages").then((module) => ({ default: module.PrivacyPage })));
const TermsPage = lazy(() => import("./pages/LegalPages").then((module) => ({ default: module.TermsPage })));
const PsiqueContractPage = lazy(() => import("./pages/LegalPages").then((module) => ({ default: module.PsiqueContractPage })));
const Nr1TermsPage = lazy(() => import("./pages/LegalPages").then((module) => ({ default: module.Nr1TermsPage })));
const Nr1ContractPage = lazy(() => import("./pages/LegalPages").then((module) => ({ default: module.Nr1ContractPage })));
const Nr1PrivacyPage = lazy(() => import("./pages/LegalPages").then((module) => ({ default: module.Nr1PrivacyPage })));
const PatientTclePage = lazy(() => import("./pages/LegalPages").then((module) => ({ default: module.PatientTclePage })));
const FroidProfessionalsPage = lazy(() => import("./pages/FroidInstitutionalPages").then((module) => ({ default: module.FroidProfessionalsPage })));
const Nr1Aep = lazy(() => import("./pages/Nr1Aep").then((module) => ({ default: module.Nr1Aep })));
const Nr1Acceptance = lazy(() => import("./pages/Nr1Acceptance").then((module) => ({ default: module.Nr1Acceptance })));
const Nr1Campaign = lazy(() => import("./pages/Nr1Campaign").then((module) => ({ default: module.Nr1Campaign })));
const Nr1ActionPlan = lazy(() => import("./pages/Nr1ActionPlan").then((module) => ({ default: module.Nr1ActionPlan })));
const Nr1Dashboard = lazy(() => import("./pages/Nr1Dashboard").then((module) => ({ default: module.Nr1Dashboard })));
const Nr1Dossier = lazy(() => import("./pages/Nr1Dossier").then((module) => ({ default: module.Nr1Dossier })));
const Nr1Effectiveness = lazy(() => import("./pages/Nr1Effectiveness").then((module) => ({ default: module.Nr1Effectiveness })));
const Nr1Explica = lazy(() => import("./pages/Nr1Explica").then((module) => ({ default: module.Nr1Explica })));
const Nr1Inventario = lazy(() => import("./pages/Nr1Inventario").then((module) => ({ default: module.Nr1Inventario })));
const ValidationStudy = lazy(() => import("./pages/ValidationStudy").then((module) => ({ default: module.ValidationStudy })));
const Nr1QuestionnairePage = lazy(() => import("./pages/Nr1QuestionnairePage").then((module) => ({ default: module.Nr1QuestionnairePage })));
const FroidSciencePage = lazy(() => import("./pages/FroidInstitutionalPages").then((module) => ({ default: module.FroidSciencePage })));
const FroidTechnologyPage = lazy(() => import("./pages/FroidInstitutionalPages").then((module) => ({ default: module.FroidTechnologyPage })));

export type FroidUser = {
  email: string;
  name?: string;
  picture?: string;
  provider?: string;
  active_organization_id?: string;
  organizations?: Array<{
    organization_id: string;
    organization_name?: string;
    roles?: string[];
  }>;
  access_status?: {
    has_profile?: boolean;
    /** Tipo já gravado no servidor. Vazio enquanto não há perfil. É ele que
     *  diz se a escolha de produto ainda está em aberto: a travessia entre
     *  cadastro clínico e empresa NR-1 é recusada pelo backend, e a tela
     *  precisa saber disso antes de deixar alguém preencher um formulário
     *  inteiro. */
    account_type?: "individual" | "organization" | "nr1_company" | "";
    lgpd_acknowledged?: boolean;
    selected_plan?: string;
    payment_status?: string;
    onboarding_required?: boolean;
    total_sessions?: number;
    used_sessions?: number;
    remaining_sessions?: number;
    /** Sessoes ja realizadas com acerto pendente. Acima do teto, o
     *  inicio de novas sessoes fica bloqueado — e o motivo precisa
     *  chegar a tela, nao so ao roteador. */
    pending_settlement_count?: number;
    admin?: boolean;
    /** O portão de acesso virou "suspensão apenas" em 09/09/2026: cadastro
     *  concluído entra, e só uma decisão administrativa corta. Os quatro
     *  campos `manual_approval_*` que viviam aqui descreviam a espera prévia,
     *  que deixou de existir — mantê-los seria publicar um contrato que o
     *  servidor não cumpre mais. */
    access_blocked?: boolean;
    access_block_status?: "" | "suspended" | "rejected";
    /** Sessões de cortesia do cadastro. `on_trial` é falso assim que houver
     *  qualquer compra — inclusive se o saldo comprado zerar depois, porque a
     *  partir dali vale a regra do cliente pagante. */
    on_trial?: boolean;
    trial_sessions?: number;
    trial_used?: number;
    trial_remaining?: number;
    trial_exhausted?: boolean;
    /** A vaga desta conta na fila da promoção dos 100 primeiros. Gravada uma
     *  vez, nunca recalculada — é a resposta auditável a "por que esta conta
     *  recebeu 20 e a seguinte 10?". Lida em AdminProfessionalDetail. */
    trial_position?: number;
    trial_notice?: string;
    trial_contact_email?: string;
  };
};

function localDevUser(): FroidUser | null {
  if (typeof window === "undefined") return null;
  if (!import.meta.env.DEV) return null;
  const isLocalhost = ["localhost", "127.0.0.1", "::1"].includes(
    window.location.hostname,
  );
  if (!isLocalhost || localStorage.getItem("froid_token") !== "dev-local") {
    return null;
  }
  try {
    const stored = JSON.parse(localStorage.getItem("froid_user") || "{}");
    return {
      email: stored.email || "dev@froid.local",
      name: stored.name || "Profissional FROID",
      provider: "local-dev",
      // Carried through so organization-scoped screens (NR-1, LGPD) can be
      // developed locally; without a tenant they render empty.
      active_organization_id: stored.active_organization_id,
      organizations: Array.isArray(stored.organizations) ? stored.organizations : undefined,
      // Idem para o estado de acesso: sem ele, onboarding_required nunca chega
      // ao roteador e as telas de cadastro ficam inalcançáveis em
      // desenvolvimento — que foi como a escolha de produto quase passou sem
      // ninguém conseguir vê-la rodando.
      access_status: stored.access_status,
    };
  } catch {
    return {
      email: "dev@froid.local",
      name: "Profissional FROID",
      provider: "local-dev",
    };
  }
}

function App() {
  const [user, setUser] = useState<FroidUser | null>(null);
  const [checkingSession, setCheckingSession] = useState(true);

  useEffect(() => {
    const token = localStorage.getItem("froid_token");
    if (!token) {
      setCheckingSession(false);
      return;
    }

    const devUser = localDevUser();
    if (devUser) {
      setUser(devUser);
      rememberProfessionalEmail(devUser.email);
      setCheckingSession(false);
      return;
    }

    fetch(apiUrl("/api/auth/me"), {
      headers: { Authorization: `Bearer ${token}` },
    })
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (data) {
          setUser(data);
          rememberProfessionalEmail(data.email);
        } else localStorage.removeItem("froid_token");
      })
      .catch(() => localStorage.removeItem("froid_token"))
      .finally(() => setCheckingSession(false));
  }, []);

  const isAuthenticated = useMemo(() => !!user, [user]);

  // Espelho em estado do que está gravado no navegador. Ver o comentário de
  // needsProductChoice: precisa ser estado para as rotas recalcularem.
  const [productChoice, setProductChoice] = useState<FroidProduct | null>(
    () => readProductChoice(),
  );

  const chooseProduct = (product: FroidProduct) => {
    saveProductChoice(product);
    setProductChoice(product);
  };

  const resetProductChoice = () => {
    clearProductChoice();
    setProductChoice(null);
  };

  const logout = () => {
    const token = localStorage.getItem("froid_token") || "";
    if (token && token !== "dev-local") {
      void fetch(apiUrl("/api/auth/logout"), {
        method: "POST",
        headers: { Authorization: `Bearer ${token}` },
      }).catch(() => undefined);
    }
    localStorage.removeItem("froid_token");
    localStorage.removeItem("froid_user");
    // A escolha de produto é do navegador, não da conta. Sem limpar aqui, quem
    // entrasse depois nesta mesma máquina herdaria a escolha de quem saiu e
    // pularia a tela — caindo no formulário do produto errado.
    resetProductChoice();
    setUser(null);
    window.location.hash = "#/login";
  };

  const carregandoAcesso = (
    <div className="flex min-h-screen items-center justify-center bg-slate-950 text-sm font-semibold text-slate-300">
      Carregando acesso FROID...
    </div>
  );

  // As telas de acesso também esperam a sessão ser conferida. Sem isso, quem já
  // estava logado via o login piscar antes de ir para o painel — e contava como
  // visita à tela de login nas estatísticas (16/12/2026).
  const acessoElement = (element: ReactNode) =>
    checkingSession ? carregandoAcesso : element;

  const protectedElement = (element: ReactNode) => {
    if (checkingSession) return carregandoAcesso;
    if (!isAuthenticated) {
      // Para onde voltar depois de entrar.
      //
      // "/dashboard" NAO conta como destino pedido. Era o valor que este
      // proprio fallback usava quando nao havia hash nenhuma, e e tambem o que
      // a URL guarda de uma sessao anterior — entao "a pessoa pediu o painel
      // detalhado" e "a pessoa nao pediu nada" chegavam aqui identicos. Como o
      // LoginPage cede a vez para afterLoginPath, o profissional era devolvido
      // ao detalhado depois do login, apesar de a casa dele ser o resumido.
      //
      // Link profundo de verdade (um paciente, um relatorio, o NR-1) continua
      // sendo respeitado: so as portas de entrada caem na casa.
      const hash =
        typeof window !== "undefined"
          ? window.location.hash.replace(/^#/, "")
          : "";
      const semDestinoProprio =
        !hash
        || hash === "/"
        || hash === "/dashboard"
        || hash.startsWith("/login")
        || hash.startsWith("/registrar");
      return (
        <LoginPage
          onLogin={setUser}
          afterLoginPath={semDestinoProprio ? HOME_CLINICO : hash}
        />
      );
    }
    return element;
  };

  const clinicalElement = (element: ReactNode) =>
    protectedElement(
      onboardingRequired(user) ? (
        <Navigate to={defaultAuthenticatedPath(user, productChoice)} replace />
      ) : (
        element
      ),
    );

  /**
   * As telas de administração da plataforma, que NÃO dependem do onboarding.
   *
   * Estavam atrás de `clinicalElement`, e a consequência era circular: o
   * administrador que nunca comprou plano de sessões para si mesmo tem
   * `onboarding_required` verdadeiro — porque `access_ready` do lado clínico
   * exige plano, pagamento e saldo — e era devolvido para a tela de escolha de
   * produto toda vez que tentava abrir /admin. Ali ele também não podia fazer
   * nada: a conta já tem cadastro clínico, então a opção de empresa aparece
   * indisponível. Ficava sem saída, e sem poder aprovar ninguém.
   *
   * Aprovar cadastro é função de operador da plataforma. Não tem relação com
   * ter comprado crédito de sessão, e amarrar as duas coisas travou justamente
   * quem destrava os outros.
   *
   * Mais restritivo que antes para quem não é admin: exige a marca explícita,
   * em vez de deixar passar qualquer conta com onboarding concluído. Quem
   * decide de verdade continua sendo o servidor, que confere o e-mail contra
   * FROID_ADMIN_EMAILS em cada requisição — aqui é só navegação.
   */
  const adminElement = (element: ReactNode) =>
    protectedElement(
      user?.access_status?.admin ? (
        element
      ) : (
        <Navigate to={defaultAuthenticatedPath(user, productChoice)} replace />
      ),
    );

  return (
    <HashRouter>
      <AgendaReminderBanner enabled={isAuthenticated && !onboardingRequired(user)} />
      <Suspense
        fallback={(
          <div className="flex min-h-screen items-center justify-center bg-slate-950 text-sm font-semibold text-slate-300">
            Carregando módulo FROID...
          </div>
        )}
      >
        <Routes>
        <Route path="/convite/:token" element={<PatientInvitePage />} />
        <Route
          path="/paciente/sessao/:sessionId"
          element={<PatientSessionPage />}
        />
        {/* Anonymous NR-1 questionnaire. Public on purpose: the worker has no
            FROID login, and the single-use token in the link is the whole
            authorization. */}
        <Route path="/avaliacao" element={<Nr1QuestionnairePage />} />
        <Route path="/paciente" element={<PatientPortalPage />} />
        <Route path="/paciente/login" element={<PatientPortalPage />} />
        <Route path="/paciente/portal" element={<PatientPortalPage />} />
        {/* Publica de proposito, como a verificacao e a recuperacao do
            profissional: quem chega aqui e justamente quem nao consegue
            entrar. O token no link do e-mail e toda a autorizacao. */}
        <Route path="/paciente/nova-senha" element={<PatientPasswordResetPage />} />
        {/* A raiz do painel NAO e uma pagina institucional.
            Ela renderizava HomePage, que embute uma copia congelada de
            froid-site/index.html: a do site foi revista em 21/08/2026 e a copia
            e de 04/08 — dezessete dias de diferenca, servidas lado a lado no
            mesmo dominio. Ninguem linkava para ca; chegava-se por acidente, e
            era exatamente o que acontecia ao sair do Administrativo.

            O site institucional vive em froid-site/ e e servido na raiz do
            dominio, com git pull. Quem cai em /app/#/ quer o produto. */}
        <Route
          path="/"
          element={
            isAuthenticated ? (
              <Navigate to={defaultAuthenticatedPath(user, productChoice)} replace />
            ) : (
              <Navigate to="/login" replace />
            )
          }
        />
        <Route path="/privacidade" element={<PrivacyPage />} />
        <Route path="/termos" element={<TermsPage />} />
        <Route path="/contrato-psique" element={<PsiqueContractPage />} />
        {/* As duas URLs antigas continuam de pe apontando para a pagina nova.
            Elas foram dadas a cliente e impressas em comprovante de aceite; o
            contrato virou um, mas link publicado que passa a dar 404 e
            problema nosso, nao de quem guardou o link. */}
        <Route path="/contrato-profissional" element={<PsiqueContractPage />} />
        <Route path="/contrato-clinica" element={<PsiqueContractPage />} />
        <Route path="/termos-nr1" element={<Nr1TermsPage />} />
        <Route path="/contrato-nr1" element={<Nr1ContractPage />} />
        <Route path="/privacidade-nr1" element={<Nr1PrivacyPage />} />
        <Route path="/tcle-paciente" element={<PatientTclePage />} />
        <Route path="/froid/ciencia" element={<FroidSciencePage />} />
        <Route path="/froid/tecnologia" element={<FroidTechnologyPage />} />
        <Route path="/froid/profissionais" element={<FroidProfessionalsPage />} />
        <Route
          path="/login"
          element={acessoElement(
            isAuthenticated ? (
              <Navigate to={defaultAuthenticatedPath(user, productChoice)} replace />
            ) : (
              <LoginPage onLogin={setUser} afterLoginPath={HOME_CLINICO} />
            ),
          )}
        />
        {/* Acesso de quem não tem conta Google. Público de propósito: são
            exatamente as telas de quem ainda não tem sessão para proteger. A
            verificação e a recuperação valem mesmo com alguém já logado — é
            comum abrir o link do e-mail na janela onde outra conta está
            aberta, e a sessão nova simplesmente substitui a anterior.

            /registrar é a MESMA tela de /login, aberta na aba de cadastro: o
            link antigo continua valendo e quem chega por ele não cai numa
            página separada de onde teria que voltar para entrar. */}
        <Route
          path="/registrar"
          element={acessoElement(
            isAuthenticated ? (
              <Navigate to={defaultAuthenticatedPath(user, productChoice)} replace />
            ) : (
              <LoginPage onLogin={setUser} afterLoginPath={HOME_CLINICO} initialMode="criar" />
            ),
          )}
        />
        {/* "Cadastrar no FROID", do site (16/12/2026, pedido do dono): abre na
            aba "Criar acesso". Ia direto para /access/register, que mostra a
            aba "Entrar" a quem não tem sessão — certo para quem volta de um
            pagamento ou perdeu a sessão no meio da ficha, e errado para quem
            acabou de clicar em cadastrar. Quem já está logado segue para a
            ficha, como antes. */}
        <Route
          path="/cadastro"
          element={acessoElement(
            isAuthenticated ? (
              <Navigate to="/access/register" replace />
            ) : (
              <LoginPage onLogin={setUser} afterLoginPath={HOME_CLINICO} initialMode="criar" />
            ),
          )}
        />
        <Route path="/verificar-email" element={<VerifyEmailPage onLogin={setUser} />} />
        <Route path="/recuperar-senha" element={<PasswordResetPage onLogin={setUser} />} />
        <Route
          path="/access/produto"
          element={protectedElement(
            !onboardingRequired(user) && !produtoQuePodeSerAcrescentado(user) ? (
              // Quem já tem os DOIS produtos não volta a escolher: não há o que
              // escolher. Era "quem já concluiu o cadastro não volta", e essa
              // regra deixou esta tela — a única porta para acrescentar o
              // segundo produto — inalcançável para toda conta concluída.
              //
              // O destino também mudou: era `/dashboard` fixo, o painel
              // CLÍNICO, para onde a empresa contratante do NR-1 não deve ser
              // mandada. `homeDoProduto` já sabe a casa de cada uma.
              <Navigate to={homeDoProduto(user)} replace />
            ) : (
              <ProductChoice
                user={user}
                onLogout={logout}
                onChoose={chooseProduct}
                onReset={resetProductChoice}
                choice={productChoice}
              />
            ),
          )}
        />
        <Route
          path="/access/empresa"
          element={protectedElement(
            needsProductChoice(user, productChoice) ? (
              // Sem escolher o produto não se sabe qual cadastro vale.
              <Navigate to="/access/produto" replace />
            ) : (
              // Continua alcançável depois de concluído: a empresa volta aqui
              // para acrescentar uma filial ou corrigir um efetivo, e por isso
              // esta rota NÃO checa onboarding_required como as outras.
              <Nr1CompanyOnboarding
                user={user}
                onUserChange={setUser}
                onLogout={logout}
              />
            ),
          )}
        />
        <Route
          path="/access/register"
          element={protectedElement(
            // A ficha clínica continua alcançável para quem NÃO tem o lado
            // clínico: é por ela que a empresa contratante do NR-1 acrescenta o
            // FROID Psique. Sem esta condição a conta dela tem
            // `onboarding_required` falso (o NR-1 já está pronto) e era
            // devolvida daqui para o painel, sem nunca conseguir se cadastrar.
            !onboardingRequired(user) &&
            (contaTemProduto(user, "individual") ||
              contaTemProduto(user, "clinic")) ? (
              <Navigate to={homeDoProduto(user)} replace />
            ) : needsProductChoice(user, productChoice) ? (
              // Chegar direto na ficha clínica por link antigo ou favorito não
              // pode pular a escolha — é ela que decide quais campos valem.
              <Navigate to="/access/produto" replace />
            ) : productChoice === "nr1" ? (
              // Escolheu empresa e caiu aqui por link antigo: o formulário
              // clínico pede CRP e plano de sessões, que não é o cadastro dela.
              <Navigate to="/access/empresa" replace />
            ) : (
              <ProfessionalOnboarding
                user={user}
                onUserChange={setUser}
                choice={productChoice}
              />
            ),
          )}
        />
        <Route
          path="/dashboard"
          element={
            protectedElement(
              bloqueadoPorSaldo(user) ? (
                // Quem ficou sem sessao NAO e redirecionado: recebe o aviso
                // aqui, com a causa e a saida.
                //
                // Redirecionar era o que prendia — `onboarding_required` fica
                // verdadeiro quando o saldo zera, o roteador mandava para
                // /admin quando a conta e administradora, e /admin nao vende
                // sessao. A pessoa caia numa tela sem relacao com o problema e
                // sem nenhuma explicacao, e toda tentativa de voltar era
                // devolvida para la.
                <AvisoSemSaldo
                  restam={user?.access_status?.remaining_sessions ?? 0}
                  usadas={user?.access_status?.used_sessions}
                  total={user?.access_status?.total_sessions}
                  pendencias={user?.access_status?.pending_settlement_count ?? 0}
                  avaliacaoEsgotada={Boolean(user?.access_status?.trial_exhausted)}
                  admin={Boolean(user?.access_status?.admin)}
                />
              ) : onboardingRequired(user) ? (
                // Era um /access/register fixo, que manda a empresa NR-1 para o
                // formulario clinico — o que pede CRP e plano de sessoes e nao e
                // o cadastro dela. defaultAuthenticatedPath ja respeita a
                // escolha de produto e leva a /access/empresa.
                <Navigate to={defaultAuthenticatedPath(user, productChoice)} replace />
              ) : (
                <Dashboard user={user} onLogout={logout} />
              ),
            )
          }
        />
        <Route
          path="/dashboard/resumido"
          element={clinicalElement(<ProfessionalDashboardSummary user={user} onLogout={logout} />)}
        />
        <Route
          path="/clinica"
          element={clinicalElement(<ClinicManagement user={user} />)}
        />
        {/* Agenda interna da clinica (Psique V2). A tela declara quando a
            clinica ainda nao ativou os papeis V2 ou o papel nao inclui agenda. */}
        <Route path="/agenda" element={clinicalElement(<AgendaDaClinica />)} />
        {/* Resgate de convite de equipe. Rota PUBLICA (espelha /convite/:token do
            paciente): o convidado chega pelo link do WhatsApp sem conta, se
            cadastra/entra na propria tela com o e-mail convidado e passa a
            integrar a equipe. A guarda de acesso clinico (e-mail do convite) vive
            no backend; o cadastro proprio exige confirmar o e-mail antes de entrar. */}
        <Route path="/entrar-clinica" element={<EntrarNaClinicaPage />} />
        <Route path="/entrar-clinica/profissional" element={<EntrarComoProfissionalPage />} />
        <Route path="/entrar-clinica/supervisor" element={<EntrarComoSupervisorPage />} />
        <Route path="/entrar-clinica/administrador" element={<EntrarComoAdministradorPage />} />
        <Route
          path="/session/:sessionId"
          element={clinicalElement(<LiveSession user={user} />)}
        />
        <Route
          path="/session/:sessionId/report"
          element={clinicalElement(<SessionReport user={user} />)}
        />
        <Route
          path="/patients/new"
          element={clinicalElement(<NewPatient />)}
        />
        <Route
          path="/patients/:patientKey"
          element={clinicalElement(<PatientDetail />)}
        />
        <Route
          path="/history"
          element={clinicalElement(<History user={user} />)}
        />
        <Route
          path="/settings"
          element={clinicalElement(<Settings user={user} />)}
        />
        <Route
          path="/psique/compra/confirmacao"
          element={clinicalElement(<PsiqueCompraConfirmacaoPage />)}
        />
        <Route
          path="/psique/compra/cancelada"
          element={clinicalElement(<PsiqueCompraCanceladaPage />)}
        />
        <Route
          path="/privacy-requests"
          element={clinicalElement(<PrivacyRequests user={user} />)}
        />
        <Route path="/validade" element={clinicalElement(<ValidationStudy user={user} />)} />
        {/* `onLogout` porque a empresa contratante do NR-1 não tem para onde
            "voltar": ela não tem painel clínico, e a porta de saída do módulo
            precisa ser a saída da sessão. Sem isto o botão a levava para
            /dashboard — a tela de pacientes do produto que ela não comprou. */}
        <Route
          path="/nr1"
          element={clinicalElement(<Nr1Dashboard user={user} onLogout={logout} />)}
        />
        <Route path="/nr1/aep" element={clinicalElement(<Nr1Aep user={user} />)} />
        {/* A camada que faltava entre a estrutura e o painel: criar
            campanha, abrir a coleta e emitir convites. Os tres endpoints
            existiam desde a migration 010 sem nenhuma tela chamando. */}
        <Route path="/nr1/campanha" element={clinicalElement(<Nr1Campaign user={user} />)} />
        {/* Prova da contratacao, e nao do texto: o contrato prova o que
            foi assinado, o comprovante prova quem assinou e quando. */}
        <Route path="/nr1/comprovante" element={clinicalElement(<Nr1Acceptance user={user} />)} />
        <Route path="/nr1/plano-de-acao" element={clinicalElement(<Nr1ActionPlan user={user} />)} />
        <Route path="/nr1/explica" element={clinicalElement(<Nr1Explica user={user} />)} />
        <Route path="/nr1/inventario" element={clinicalElement(<Nr1Inventario user={user} />)} />
        <Route path="/nr1/dossie" element={clinicalElement(<Nr1Dossier user={user} />)} />
        <Route
          path="/nr1/eficacia"
          element={clinicalElement(<Nr1Effectiveness user={user} />)}
        />
        <Route
          path="/admin"
          element={adminElement(<AdminDashboard user={user} />)}
        />
        <Route
          path="/admin/professional/:professionalEmail"
          element={adminElement(<AdminProfessionalDetail user={user} />)}
        />
        <Route
          path="/admin/patient/:patientId"
          element={adminElement(<AdminPatientDetail user={user} />)}
        />
        </Routes>
      </Suspense>
    </HashRouter>
  );
}

export default App;
