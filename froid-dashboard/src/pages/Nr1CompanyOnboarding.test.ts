import { describe, expect, it } from "vitest";
import { readFileSync } from "node:fs";
import { join } from "node:path";

/**
 * Travas do cadastro guiado da empresa NR-1.
 *
 * A primeira é de segurança e não de interface. A empresa precisa entrar como
 * `nr1_company`, porque é esse valor que produz uma organização `enterprise` —
 * e só nesse tipo o servidor retira dos papéis do empregador as permissões
 * clínicas identificadas. Trocado por "organization", o cadastro criaria uma
 * CLÍNICA, e o dono da empresa passaria a carregar patients.read_all e
 * reports.read_all.
 */

const PAGINA = readFileSync(join(__dirname, "Nr1CompanyOnboarding.tsx"), "utf-8");
/** Texto de JSX quebra em varias linhas. Procurar frase sem normalizar reprova
 *  codigo correto — foi assim que a primeira versao deste arquivo falhou em
 *  "nao recebe prontuario", com as duas palavras em linhas diferentes. */
const PAGINA_CORRIDA = PAGINA.replace(/\s+/g, " ");
const APP = readFileSync(join(__dirname, "..", "App.tsx"), "utf-8");
const ESCOLHA = readFileSync(join(__dirname, "ProductChoice.tsx"), "utf-8");
const ROTAS = readFileSync(
  join(__dirname, "..", "lib", "product-choice.ts"),
  "utf-8",
);

describe("a empresa não pode virar clínica", () => {
  it("envia account_type nr1_company", () => {
    expect(PAGINA).toContain('account_type: "nr1_company"');
  });

  it("nunca envia account_type organization", () => {
    expect(PAGINA).not.toContain('account_type: "organization"');
  });

  it("declara na tela o que o empregador não recebe", () => {
    // O texto não é decorativo: é a promessa que o tipo de organização
    // sustenta tecnicamente, e precisa estar visível antes do cadastro.
    expect(PAGINA_CORRIDA).toMatch(/n[aã]o recebe resposta individual/i);
    expect(PAGINA_CORRIDA).toMatch(/n[aã]o recebe prontu[aá]rio/i);
    expect(PAGINA_CORRIDA).toMatch(/estrutural/i);
  });
});

describe("o caminho até a tela", () => {
  it("a escolha NR-1 leva ao cadastro da empresa", () => {
    // O destino saiu da tela e virou pathForProduct, para que a rota do NR-1
    // seja a MESMA em todo lugar que decide para onde mandar quem ainda está
    // se cadastrando. Antes o App mandava todo mundo para /access/register, e
    // a empresa reaparecia no formulário clínico.
    expect(ESCOLHA).toContain("pathForProduct(produto)");
    expect(ROTAS).toContain('return product === "nr1" ? "/access/empresa"');
  });

  it("a empresa NR-1 vira account_type nr1_company na origem da escolha", () => {
    // É este mapa que decide o organization_type no servidor. Trocar "nr1"
    // para "organization" aqui criaria uma clínica com os dados da empresa.
    expect(ROTAS).toContain('nr1: "nr1_company"');
    expect(ROTAS).toContain('clinic: "organization"');
    expect(ROTAS).toContain('individual: "individual"');
  });

  it("quem não escolheu produto não entra direto", () => {
    const rota = APP.slice(
      APP.indexOf('path="/access/empresa"'),
      APP.indexOf('path="/access/empresa"') + 700,
    );
    expect(rota).toContain("needsProductChoice(user, productChoice)");
    expect(rota).toContain('<Navigate to="/access/produto" replace />');
  });

  it("continua alcançável depois de concluído o cadastro", () => {
    // A empresa volta aqui para acrescentar filial ou corrigir efetivo. Se a
    // rota checasse onboarding_required como as outras, ficaria trancada
    // justamente para quem já é cliente.
    const rota = APP.slice(
      APP.indexOf('path="/access/empresa"'),
      APP.indexOf('path="/access/empresa"') + 700,
    );
    expect(rota).not.toContain("!onboardingRequired(user)");
  });
});

describe("a estrutura é ensinada enquanto é preenchida", () => {
  it("separa estabelecimento de departamento", () => {
    // Foi o mal-entendido comercial que precos.html precisou desfazer: cinco
    // setores no mesmo endereço são uma base, não cinco.
    expect(PAGINA_CORRIDA).toMatch(/n[aã]o é estabelecimento/i);
  });

  it("avisa dos dois portões no momento em que o efetivo é digitado", () => {
    // Havia um PISO_UNIDADE = 75 fixo aqui, herdado de quando o único portão
    // era o de anonimato. Desde a migration 025 a exigência depende do efetivo,
    // então o aviso tem de ser derivado do mesmo espelho que o resto do painel
    // usa — número fixo voltaria a prometer o que o banco vai suprimir.
    // A checagem e pela DECLARACAO, nao pela palavra: o comentario que
    // explica por que a constante saiu precisa poder cita-la pelo nome.
    expect(PAGINA).not.toMatch(/const PISO_UNIDADE\s*=/);
    expect(PAGINA).toContain("nr1-representatividade");
    expect(PAGINA).toContain("exigidoNoRecorte");
    expect(PAGINA_CORRIDA).toMatch(/recorte pr[oó]prio/i);
    expect(PAGINA_CORRIDA).toMatch(/censo/i);
  });

  it("nomeia a AEP quando a unidade não alcança nem o piso absoluto", () => {
    // Abaixo de 50 nenhuma campanha publica, por mais adesão que haja. Dizer só
    // "não dá" deixa a empresa sem caminho de conformidade — e ela tem um.
    expect(PAGINA).toContain("PISO_CAMPANHA");
    expect(PAGINA_CORRIDA).toMatch(/AEP/);
  });

  it("explica que setor sem recorte não é falha", () => {
    // "Suprimido" era o verbo do banco, não o do cliente: quem lê entende
    // punição. O que precisa continuar dito é a razão (anonimato) e o que NÃO
    // se perde (a resposta continua contando para o resultado da empresa).
    expect(PAGINA_CORRIDA).toMatch(/n[aã]o por falha/i);
    expect(PAGINA_CORRIDA).toMatch(/anonimato de quem respondeu/i);
    expect(PAGINA_CORRIDA).toMatch(/contando para o resultado da empresa/i);
  });

  it("avisa quando a soma dos setores passa do efetivo da unidade", () => {
    expect(PAGINA).toContain("somaSetores > site.headcount");
  });

  it("diz no cadastro que o setor pequeno não terá recorte, e o que fazer", () => {
    // Descobrir isso no fim da coleta é tarde: a estrutura já foi montada, as
    // pessoas já responderam, e a única correção possível — redesenhar o
    // agrupamento — não cabe mais.
    expect(PAGINA).toContain("PISO_RECORTE");
    expect(PAGINA).toContain("const pequenos");
    expect(PAGINA_CORRIDA).toMatch(/sem recorte pr[oó]prio/i);
    expect(PAGINA_CORRIDA).toMatch(/um único setor/i);
  });

  it("faz a conta antes de sugerir a fusão", () => {
    // Sugerir "junte os pequenos" sem somar produz o pior conselho possível:
    // três setores de 3 continuam sem recorte depois de fundidos, e a empresa
    // refez a estrutura à toa.
    expect(PAGINA).toContain("somaPequenos");
    expect(PAGINA_CORRIDA).toMatch(/Mesmo somados chegam a apenas/);
  });

  it("condiciona a fusão à semelhança do trabalho", () => {
    // A ressalva não é retórica. A NR-1 avalia condição de trabalho, e a coorte
    // só significa alguma coisa se as pessoas dentro dela estiverem expostas ao
    // mesmo. Sem esta frase o conselho vira instrução para diluir risco: o
    // grupo menor desaparece dentro do maior e a média não descreve nenhum dos
    // dois. Se alguém remover isto, este teste é o que barra.
    expect(PAGINA_CORRIDA).toMatch(/trabalho semelhante/i);
    expect(PAGINA_CORRIDA).toMatch(/n[aã]o descreve nenhum dos dois/i);
  });
});

describe("a conferência entrega a próxima tela, não uma lista de pendências", () => {
  /**
   * Esta caixa já foi uma lista intitulada "o que falta antes da primeira
   * campanha" terminada num `mailto:`. Nada faltava — os itens eram os campos
   * da tela seguinte — e o cliente lia que havia sido barrado. Cadastro que
   * termina pedindo para o cliente escrever um e-mail não termina.
   */

  it("nomeia o canal de apoio e diz que é ele que libera a coleta", () => {
    expect(PAGINA_CORRIDA).toMatch(/canal de apoio/i);
    expect(PAGINA_CORRIDA).toMatch(/deixar a coleta abrir/i);
  });

  it("não oferece e-mail como caminho para configurar a campanha", () => {
    // O `mailto:` continua legítimo onde é suporte (cadastro pendente de
    // liberação). O que não pode voltar é ele ser a saída de um passo que a
    // própria tela seguinte resolve.
    const conferencia = PAGINA_CORRIDA.slice(
      PAGINA_CORRIDA.indexOf('caminho === "campanha"'),
    );
    expect(conferencia).toContain('to="/nr1/campanha"');
    expect(conferencia.slice(0, conferencia.indexOf('to="/nr1/campanha"')))
      .not.toContain("mailto");
  });

  it("apresenta os critérios padrão como válidos, e o alinhamento como opcional", () => {
    // Dizer "critérios de gradação" numa lista de pendências fazia o cliente
    // acreditar que o inventário não sairia sem um documento que ele não tem.
    // Sai: o padrão FROID é ancorado na norma, e alinhá-lo à matriz do PGR da
    // empresa é refinamento posterior.
    expect(PAGINA_CORRIDA).toMatch(/crit[eé]rios padr[aã]o FROID/i);
    expect(PAGINA_CORRIDA).toMatch(/opcional/i);
    expect(PAGINA_CORRIDA).toMatch(/PGR/);
  });

  it("traz o canal de contato combinado", () => {
    expect(PAGINA).toContain('const CONTATO = "froid@froid.com.br"');
  });
});

describe("arquivar, nunca excluir", () => {
  it("a tela só oferece arquivamento", () => {
    // O inventário aponta para a unidade e precisa sobreviver vinte anos
    // (1.5.7.3.3.1). A tela não pode oferecer um botão que o servidor recusa.
    expect(PAGINA).toContain('status: "archived"');
    expect(PAGINA).not.toContain('method: "DELETE"');
  });
});

describe("o passo final não assume campanha", () => {
  /**
   * Uma empresa de 30 pessoas montava a estrutura inteira e recebia, no fim,
   * uma lista do que faltava "antes da primeira campanha" — campanha que nunca
   * ia publicar nada, porque o piso de 50 respostas é absoluto e não depende de
   * adesão. A AEP, que é o caminho dela e é obrigatória para ela, não aparecia
   * em lugar nenhum. O passo 4 passou a bifurcar pelo porte declarado.
   */

  it("deriva o caminho do efetivo somado, e não de constante", () => {
    expect(PAGINA).toContain("caminhoDoPorte");
    expect(PAGINA).toContain("const efetivoTotal");
    expect(PAGINA).toContain('caminho === "aep"');
    expect(PAGINA).toContain('caminho === "censo"');
    expect(PAGINA).toContain('caminho === "campanha"');
  });

  it("abaixo do piso absoluto oferece a AEP como caminho, não como consolo", () => {
    // `.{0,80}` porque a sigla sai por <Sigla>, que insere marcação entre as
    // palavras: travar a frase literal reprovaria a expansão da sigla, que é
    // exatamente o que se quer poder fazer.
    expect(PAGINA_CORRIDA).toMatch(/O caminho desta empresa é a.{0,80}AEP/);
    expect(PAGINA).toContain('to="/nr1/aep"');
    expect(PAGINA_CORRIDA).toMatch(/Abrir a AEP desta empresa/);
  });

  it("diz por que adesão não resolve, em vez de só negar", () => {
    // Sem o "não depende de adesão" a empresa conclui que basta insistir com o
    // pessoal — e insiste, e não fecha, e descobre tarde.
    expect(PAGINA_CORRIDA).toMatch(/não depende de adesão/i);
  });

  it("nomeia a dispensa de PGR sem estendê-la à AEP", () => {
    // ME/EPP são dispensadas do PGR e NÃO da AEP. Confundir os dois é o erro
    // que faria a empresa pequena achar que não deve nada.
    expect(PAGINA_CORRIDA).toMatch(/dispensadas do.{0,80}PGR/);
    expect(PAGINA_CORRIDA).toMatch(/obrigatória para toda organização/i);
  });

  it("na faixa de censo mostra o número exigido, não um adjetivo", () => {
    expect(PAGINA).toContain("exigidoNaCampanha(efetivoTotal)");
    expect(PAGINA_CORRIDA).toMatch(/uma única recusa suspende o inventário/i);
  });

  it("mantém a AEP obrigatória também para quem tem porte de campanha", () => {
    // O questionário caracteriza a exposição; não comprova a gestão sozinho.
    expect(PAGINA).toContain('caminho !== "aep"');
    expect(PAGINA_CORRIDA).toMatch(/Em qualquer porte a.{0,80}AEP/);
  });
});

describe("a entrada do NR-1 fica fora do painel Psique", () => {
  /**
   * A porta de conformidade saiu do painel Psique: ali ela misturava o produto
   * clinico com o produto empresarial. A entrada operacional do NR-1 vive em
   * /admin, que troca a organizacao antes de abrir /nr1.
   */

  const PAINEL = readFileSync(join(__dirname, "Dashboard.tsx"), "utf-8");

  it("o painel Psique não oferece o botão de conformidade NR-1", () => {
    expect(PAINEL).not.toContain("Conformidade NR-1");
    expect(PAINEL).not.toContain("Painel de conformidade NR-1");
  });

  it("a contratação e a estrutura da empresa continuam alcançáveis", () => {
    expect(PAINEL).toContain("Contratar NR-1");
    expect(PAINEL).toContain("Estrutura da empresa");
  });

  it("o passo final leva ao produto, não ao painel clínico", () => {
    expect(PAGINA).toContain('caminho === "aep" ? "/nr1/aep" : "/nr1"');
    expect(PAGINA_CORRIDA).not.toMatch(/to="\/dashboard" className="rounded-lg bg-amber-500/);
  });

  it("/dashboard não devolve a empresa ao formulário clínico", () => {
    // onboardingRequired + /access/register fixo mandava a empresa NR-1 para a
    // ficha que pede CRP e plano de sessões. defaultAuthenticatedPath respeita
    // a escolha de produto.
    // O recorte vai ate a PROXIMA rota, e nao ate o primeiro "/>": desde que
    // /dashboard passou a renderizar <AvisoSemSaldo />, que e auto-fechado, o
    // limite antigo cortava o bloco antes do trecho que importa.
    const rota = APP.slice(APP.indexOf('path="/dashboard"'));
    const proxima = rota.indexOf('path="', 20);
    const bloco = rota.slice(0, proxima > 0 ? proxima : rota.length);
    expect(bloco).not.toContain('to="/access/register"');
    expect(bloco).toContain("defaultAuthenticatedPath(user, productChoice)");
  });
});

describe("a empresa já cadastrada não pode cair num beco", () => {
  // O defeito: `setPasso(2)` só acontecia dentro de `salvarEmpresa`, e os
  // campos do passo 1 nasciam vazios. Quem voltasse para acrescentar uma
  // filial — o motivo pelo qual esta rota continua alcançável — precisava
  // redigitar razão social, CNPJ e responsável para conseguir passar.
  it("carrega o perfil gravado e preenche os campos", () => {
    expect(PAGINA).toContain('chamar("/api/professional/profile")');
    expect(PAGINA).toContain("setJaCadastrada(true)");
    // Era `perfil.organization_document`. A empresa passou a poder ser o
    // cadastro PRIMÁRIO desta conta ou o SEGUNDO, acrescentado por uma clínica
    // que contratou a avaliação — e ler só o primário deixava a clínica
    // reabrindo a tela com todos os campos vazios, como se o cadastro que ela
    // acabou de fazer não existisse.
    expect(PAGINA).toContain("empresa.organization_document");
    expect(PAGINA).toContain("perfil.second_account");
  });

  it("oferece caminho direto aos estabelecimentos", () => {
    expect(PAGINA).toContain("Ir direto aos estabelecimentos");
    expect(PAGINA_CORRIDA).toMatch(/jaCadastrada && organizationId/);
  });

  it("nunca pré-marca o aceite do contrato", () => {
    // `reconhece` descreve um fato já gravado e pode voltar marcado. O aceite
    // do contrato não: ele é o ato que a pessoa está praticando agora, e
    // marcá-lo por ela é assinar no lugar dela.
    expect(PAGINA).toContain("if (perfil.lgpd_acknowledged) setReconhece(true)");
    expect(PAGINA).not.toMatch(/setContratoAceito\(true\)/);
  });

  it("diz que salvar de novo é o que registra o aceite", () => {
    // É este o caminho da reunião: a empresa já existe, e o que falta é o
    // aceite dos documentos com a data de hoje.
    expect(PAGINA_CORRIDA).toMatch(/registra o aceite dos documentos/i);
    expect(PAGINA).toContain("Registrar aceite e continuar");
  });
});

describe("contratar sem prova de aceite não pode acontecer", () => {
  // Descoberto em 26/08/2026: FROID_LEGAL_ACCEPTANCE_REQUIRED vale `false` em
  // produção, e o primeiro cadastro real respondeu sucesso com o livro de
  // aceites vazio. A variável é global — governa também o TCLE do paciente,
  // onde a dispensa pode ser legítima. Nesta tela não é: aqui se CONTRATA.
  it("não condiciona o aceite à variável global do servidor", () => {
    expect(PAGINA).not.toContain("catalogo?.acceptance_required && !contratoAceito");
    expect(PAGINA_CORRIDA).toMatch(/if \(!contratoAceito\) \{/);
  });

  it("recusa concluir quando os documentos não carregaram", () => {
    // Sem catálogo não há caixa de aceite na tela. Deixar passar registraria
    // contratação sem aceite justamente no caso em que ninguém perceberia.
    expect(PAGINA).toContain("if (!paraAceitar.length)");
    expect(PAGINA_CORRIDA).toMatch(/não foi concluído de propósito/);
  });
});

describe("efetivo zero não trava a etapa de valor", () => {
  /**
   * Cliente real, 25/11/2026: 1 estabelecimento com efetivo 0 chegou à etapa
   * Valor e ficou em "Calculando…" para sempre. `carregarValor` saía em
   * silêncio sem preencher valor nem erro, e a tela confundia "falta dado"
   * com "ainda calculando".
   */
  it("a etapa de valor diz o que falta, em vez de calcular para sempre", () => {
    expect(PAGINA).toContain("faltaParaCalcular");
    expect(PAGINA_CORRIDA).toContain("{!faltaParaCalcular && !valor && !erroDoValor && (");
    expect(PAGINA_CORRIDA).toMatch(/O efetivo total está em 0/);
  });

  it("estabelecimento não é criado sem efetivo", () => {
    expect(PAGINA_CORRIDA).toContain('tipo === "site" && !(Number(efetivo) > 0)');
  });

  it("o efetivo pode ser corrigido sem arquivar", () => {
    expect(PAGINA_CORRIDA).toContain("body: JSON.stringify({ headcount: Number(efetivo) })");
    expect(PAGINA).toContain("Salvar efetivo");
  });

  it("nenhuma porta leva à etapa de valor com efetivo 0", () => {
    expect(PAGINA_CORRIDA).toContain("disabled={!estabelecimentos.length || !efetivoTotal}");
    // Valor passou a ser a etapa 5 em 30/11/2026, com "Funções de liderança"
    // na 4 — que não exige efetivo, só estabelecimento.
    expect(PAGINA_CORRIDA).toContain("if (numero >= 5 && !efetivoTotal)");
  });

  it("o Explica abre na resposta desse caso", () => {
    expect(PAGINA).toContain('"valor-nao-calcula"');
    const explica = readFileSync(
      join(__dirname, "..", "lib", "nr1-explica-conteudo.ts"),
      "utf-8",
    );
    expect(explica).toContain('id: "valor-nao-calcula"');
  });
});
