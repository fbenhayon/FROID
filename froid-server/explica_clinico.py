# -*- coding: utf-8 -*-
"""FROID Explica clinico: o glossario do painel, as zonas e o contrato de resposta.

POR QUE ESTE MODULO EXISTE
--------------------------
06/09/2026. Dentro de uma sessao, um profissional perguntou ao FROID Explica
"o que quer dizer isso IND. ESPECTRAL 0.110". A resposta foi:

    "A metrica IND. ESPECTRAL 0.110 nao esta diretamente mencionada nas
     informacoes disponiveis sobre os biomarcadores ou metricas da sessao."

A resposta era honesta e o defeito era nosso. O painel escreve na tela
`IND. ESPECTRAL`; o contexto enviado ao modelo carrega `spectral_band_index`.
Camada nenhuma traduzia um no outro — o profissional le, na nossa propria tela,
um nome que o nosso proprio assistente nunca recebeu. E o padrao 2.1 do rigor
de engenharia: a peca existe, esta correta, e nada a consome.

Na mesma conversa ele perguntou "o que quer dizer e como interpreto ZONAS
Zona 12". A resposta parafraseou os avisos da ficha tecnica — "as zonas nao sao
diagnosticos" — e nao disse o unico fato que a pergunta pedia: a Zona 12 e o
eixo "Crencas e Acoes Conflitantes vs. Crencas e Acoes Congruentes", ela e uma
dos eixos legados de conversa. Desde 06/10/2026 a face possui sete familias
descritivas independentes: nenhuma regra facial atribui conflito a essa zona.

O QUE ESTE MODULO GARANTE
-------------------------
1. **O rotulo da tela e uma chave de busca.** Quem pergunta por "IND.
   ESPECTRAL", "SUB-H 5-12" ou "DNA FLOOD" recebe a ficha daquele indice, com
   a chave interna, o que de fato entra na conta e a escala.
2. **Valor medido ou ausencia declarada — nunca preenchido.** Chave ausente do
   contexto e chave presente valendo `None` sao coisas diferentes, e as duas
   sao ditas com o nome que tem. Zero aqui seria uma afirmacao sobre a voz do
   paciente (regra 1.1).
3. **As doze zonas vem de `froid_core`, nao de uma copia.** Numero com duas
   fontes diverge em silencio (padrao 2.7).
4. **O contrato de resposta e explicito.** Antes, a unica exigencia de forma
   era "de modo objetivo" — e "objetivo" produziu dois paragrafos de ressalva
   sobre uma pergunta que pedia uma leitura. O contrato abaixo diz o que a
   resposta precisa conter para ser util a quem esta com um paciente na frente.

O QUE ELE DELIBERADAMENTE NAO FAZ
---------------------------------
Nao amplia o que o FROID afirma. Toda a profundidade abaixo e sobre a MEDIDA —
o que entra na conta, contra que referencia, o que a move, o que a invalida, e
que pergunta clinica ela habilita. A ponte da medida para a hipotese continua
sendo do profissional, e a secao "limite" de cada ficha existe para dizer
exatamente onde a medida para.

Ver `knowledge/approved/Notas_tecnicas_FROID/FROID_Fronteira_Medida_Interpretacao.md`.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import froid_core
import froid_facs


# ---------------------------------------------------------------------------
# As doze zonas, da fonte
# ---------------------------------------------------------------------------

# Uma fonte so. A tentacao de escrever os doze eixos aqui como texto e
# exatamente o espelho de numero da secao 2.7: a lista sobreviveria a uma
# renomeacao no motor e o Explica passaria a ensinar o nome antigo.
ZONAS: Dict[int, str] = dict(froid_core.PERCEPTION_ZONES)

MODELOS_DE_COMPROMISSO: Dict[int, Dict[str, Any]] = dict(froid_core.COMMITMENT_MODELS)

CORES_DE_DESVIO: Tuple[Tuple[str, str], ...] = (
    ("BRANCO", "desvio <= -0,50 — banda com energia abaixo da linha de base"),
    ("AZUL", "-0,50 a 0,50 — desequilibrio baixo"),
    ("VERDE", "0,50 a 1,50 — desequilibrio medio"),
    ("AMARELO", "1,50 a 3,00 — desequilibrio alto"),
    ("VERMELHO", "acima de 3,00 — desequilibrio extremo"),
    ("PRETO", "energia vocal media acima do dobro da linha de base (excesso global)"),
    ("CINZA", "nenhuma banda passou de 0,30 de desvio (energia distribuida)"),
)

# As sete famílias vêm diretamente do motor; não copiar regras por zona.
FAMILIAS_FACIAIS = froid_facs.FACIAL_FAMILIES
REGRAS_FACIAIS: Dict[int, Tuple[Tuple[str, ...], str]] = {}


# ---------------------------------------------------------------------------
# O de-para do painel
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Indice:
    """Uma linha da tabela de metricas do painel, com o que o modelo precisa.

    `rotulo` e literalmente o que esta escrito na tela do profissional.
    `chave` e o nome do campo no contexto enviado pelo painel — o elo que
    faltava. `marcador` e a chave em `all_markers`, quando o servidor calcula
    faixa para aquele indice; vazio quando nao ha regua.
    """

    rotulo: str
    chave: str
    unidade: str
    medida: str
    leitura: str
    abre: str
    limite: str
    marcador: str = ""
    sinonimos: Tuple[str, ...] = field(default_factory=tuple)
    #: Referencia cientifica que sustenta A MEDIDA, quando existe uma.
    #:
    #: Vazio nao e esquecimento: e a resposta certa para IPM, IDM, zonas,
    #: bandas de modulacao, sub-harmonicos e indices DNA, que sao composicoes
    #: proprias do FROID sem estudo publicado que as sustente. Declarar o
    #: vazio vale mais que emprestar a citacao do vizinho.
    referencias: Tuple[str, ...] = field(default_factory=tuple)


# Quantas fichas longas entram no prompt. Oito e o que cabe sem empurrar a
# transcricao e o contexto cientifico para fora da janela do modelo; uma
# pergunta que cite trinta rotulos recebe as oito primeiras e o AVISO do que
# ficou de fora, nunca um recorte silencioso.
MAX_FICHAS = 8


# As referencias, escritas UMA vez. Os rotulos sao os mesmos de
# `KNOWLEDGE_SOURCE_LABELS` em main.py, e o teste compara os dois: citacao
# com texto proprio seria uma segunda versao da mesma fonte.
REF_MFCC = "Referencia cientifica: Davis e Mermelstein (1980), MFCC"
REF_PRAAT = "Referencia cientifica: Boersma e Weenink, Praat/acustica vocal"
REF_OPENSMILE = "Referencia cientifica: Eyben, Wollmer e Schuller (2010), openSMILE"
# REF_FACS saiu em 04/12/2026: a unica ficha que o citava era a DISSO., que
# passou a "nao apurada" (sem relacao validada entre canais), e citar FACS
# para um indice que nao se mede seria emprestar autoridade. O rotulo segue
# no acervo de main.py (ref_facs_ekman), para as perguntas sobre AUs.
REF_YAMAMOTO = "Referencia cientifica: Yamamoto et al. (2020), PLOS ONE, fala e gravidade da depressao"


_BASE_DO_PACIENTE = (
    "Toda leitura e contra a linha de base do proprio paciente, medida na "
    "calibracao desta sessao. Nao ha norma populacional para este indice."
)


CATALOGO: Tuple[Indice, ...] = (
    Indice(
        rotulo="CORTE",
        chave="",
        unidade="minutos",
        medida=(
            "Janela temporal decorrida desde o ultimo corte semantico, automatico "
            "ou fechado pelo profissional. Nao e medida de voz nem de face: e o "
            "recorte sobre o qual todas as outras linhas da tabela sao calculadas."
        ),
        leitura=(
            "Toda metrica da tabela e a MEDIA das amostras dentro deste corte. "
            "Corte curto tem poucas amostras e media instavel; corte longo dilui "
            "um pico dentro do periodo inteiro."
        ),
        abre=(
            "Quando um valor parecer estranho, o primeiro cruzamento e com o "
            "corte: fechar o corte no momento em que algo aconteceu na sala "
            "separa o trecho e faz a media daquele trecho existir sozinha."
        ),
        limite="Nao mede nada do paciente. E o denominador das outras medidas.",
    ),
    Indice(
        rotulo="IPM",
        chave="ipm_score",
        marcador="ipm_hyper",
        unidade="0 a 100",
        medida=(
            "Indice de Potencia Multimodal. A = media dos desvios ABSOLUTOS das "
            "12 bandas vocais contra a linha de base; C = a ativacao medida no "
            "repouso desta pessoa, nesta sessao, durante a calibracao. "
            "IPM = 100 x sigmoide(k x ln(A / C))."
        ),
        leitura=(
            "50 nao significa 'medio': significa ATIVACAO IGUAL AO REPOUSO DESTA "
            "PESSOA. Acima de 50 e acima do proprio repouso dela, nao acima de "
            "outras pessoas. A escala e logaritmica e simetrica — metade da "
            "ativacao afasta de 50 tanto quanto o dobro. "
            "Um IPM exatamente 50 e constante e sinal de calibracao ausente: sem "
            "repouso medido o motor devolve 50 declaradamente neutro, e nao uma "
            "leitura de equilibrio."
        ),
        abre=(
            "IPM e magnitude sem direcao — quem da a direcao e o IDM, e o par "
            "vale mais que qualquer um dos dois. O cruzamento produtivo e com o "
            "TEMA do corte: a mesma elevacao sobre conteudo administrativo e "
            "sobre uma perda pedem hipoteses diferentes. Perguntas que a leitura "
            "habilita: a subida veio antes ou depois da fala mudar de assunto? "
            "ela se sustentou no corte seguinte ou voltou ao repouso?"
        ),
        limite=(
            "Nao e gravidade, nao e risco, nao classifica a pessoa contra outras "
            "e nao tem validade convergente estabelecida contra instrumento "
            "psicometrico."
        ),
        sinonimos=("indice de potencia multimodal", "potencia multimodal"),
    ),
    Indice(
        rotulo="IDM",
        chave="idm_score",
        unidade="desvio com sinal",
        medida=(
            "Indice de Desvio Multimodal. Media COM SINAL dos desvios das 12 "
            "zonas. Positivo = energia acima da linha de base (hiperativacao); "
            "negativo = abaixo (hipoativacao)."
        ),
        leitura=(
            "E a bussola, e o sinal e a informacao principal. IDM proximo de zero "
            "NAO significa equilibrio: pode ser cancelamento entre zonas que se "
            "moveram em direcoes opostas. E por isso que o mapa das doze zonas "
            "existe ao lado do resumo — o resumo sozinho esconde exatamente esse "
            "caso."
        ),
        abre=(
            "O par (IPM, IDM) tem quatro quadrantes de leitura e cada um sugere "
            "uma pergunta diferente. IPM alto com IDM proximo de zero e dispersao: "
            "muita energia repartida em direcoes contrarias — vale abrir o mapa "
            "zonal e olhar QUAIS zonas se opoem. IPM alto com IDM francamente "
            "negativo e um perfil diferente de IPM alto com IDM positivo, e a "
            "distincao esta visivel no painel."
        ),
        limite=(
            "Mede desequilibrio distributivo, nao valencia emocional. Afastar-se "
            "de zero nao torna a concentracao patologica."
        ),
        sinonimos=("indice de desvio multimodal", "bussola"),
    ),
    Indice(
        rotulo="ZONAS", chave="dominant_zone", marcador="zone_extreme",
        unidade="numero da banda (1 a 12) e escore de desvio",
        medida="12 bandas log-espacadas de 65,4 Hz a 1975,5 Hz. Desvio = (energia - baseline) / baseline, sem multiplicador facial.",
        leitura="Persistencia entre janelas vale mais que um pico isolado; as bandas nao identificam emocao.",
        abre="Os eixos sao vocabulario legado de conversa, nao estados psicologicos medidos.",
        limite="Nao existe correspondencia validada entre banda de frequencia e conflito psicologico. Familias faciais sao apuradas separadamente.",
        sinonimos=("zona", "zona dominante", "zonas froid", "mapa zonal"),
    ),
    Indice(
        rotulo="TOM",
        chave="emotional_tone",
        unidade="categoria",
        medida=(
            "SEM CAPACIDADE DE APURACAO HOJE. O campo existe no contrato de dados "
            "e o servidor o publica VAZIO de proposito: categorizar tom exigiria "
            "fundir ritmo de fala, semantica e energia vocal sob um criterio "
            "definido e defensavel, e esse criterio nao existe no FROID. Ate "
            "02/09/2026 o campo era sorteado; o sorteio foi removido e nada o "
            "substituiu."
        ),
        leitura=(
            "A tabela mostra '--'. Isso e ausencia declarada, nao tom neutro. Se "
            "algum documento ou tela apresentar um tom categorizado para esta "
            "sessao, e remanescente a corrigir."
        ),
        abre=(
            "O que existe no lugar e melhor decomposto: a transcricao diz o "
            "conteudo, F0 e IPM dizem a ativacao, o mapa zonal diz a distribuicao. "
            "Tom, como sintese, e leitura do profissional."
        ),
        limite="Nao afirme tom emocional a partir deste campo. Ele esta vazio.",
        sinonimos=("tom emocional",),
    ),
    Indice(
        rotulo="P/MIN",
        chave="words_per_minute",
        unidade="palavras por minuto",
        medida=(
            "Palavras por minuto DO PACIENTE, contadas no navegador a partir das "
            "linhas transcritas com prefixo PC dentro do corte. A fala do "
            "profissional (prefixo DR) e excluida."
        ),
        leitura=(
            "Nulo quando o paciente nao tem NENHUMA linha transcrita na janela — e "
            "ausencia de apuracao, nao 'zero palavra por minuto'. Havendo linha, o "
            "valor e medida e vale inclusive quando baixo. "
            "Em 06/09/2026 este numero somava as duas falas: um profissional que "
            "falava rapido elevava o 'ritmo do paciente' sem o paciente dizer "
            "palavra. Corrigido; se um relatorio antigo mostrar cadencia sem fala "
            "do paciente, e daquele defeito."
        ),
        abre=(
            "Cadencia e o marcador mais legivel de mudanca dentro da sessao: "
            "aceleracao, lentificacao e bloqueio aparecem antes na contagem que na "
            "impressao. O cruzamento util e com o corte — o que mudou entre o "
            "corte anterior e este — e com F0."
        ),
        limite=(
            "Depende inteiramente da qualidade da transcricao. Trecho nao "
            "transcrito e trecho nao contado."
        ),
        sinonimos=("palavras por minuto", "ritmo de fala", "wpm"),
    ),
    Indice(
        rotulo="CADÊNCIA",
        # Sem campo proprio: o valor chega ao modelo pela tabela de metricas
        # do painel (simplifiedMetricEntries), identificado pelo rotulo.
        chave="",
        unidade="variacao percentual com sinal e faixa",
        medida=(
            "Variacao das palavras por minuto NA FALA DO PACIENTE no corte contra "
            "as dos 60 segundos iniciais DESTA sessao — so a fala dele, nas duas "
            "medidas (desde 11/11/2026; antes usava a janela inteira e a fala do "
            "profissional entrava na conta). Faixas: na referencia (menos de "
            "15%), acelerada ou lentificada (15% a 30%), muito acelerada ou muito "
            "lentificada (30% ou mais). Os cortes de 15% e 30% sao escolha de "
            "produto, nao valores validados: a literatura verificada nao traz "
            "corte de variacao para um individuo."
        ),
        leitura=(
            "E a regua do proprio paciente NESTA sessao. Mostra REACAO dentro da "
            "sessao (a fala muda ao entrar num assunto), nao o ESTADO em que ele "
            "chegou: se entrou nervoso ou deprimido, a referencia ja nasce "
            "alterada, e a sessao inteira pode parecer 'na referencia'. Diga isso "
            "quando a pergunta for sobre o estado do paciente. "
            "'--' e ausencia de apuracao: falta fala do paciente no corte ou nos "
            "60 s iniciais."
        ),
        abre=(
            "Cruze a variacao com o tema do corte, com F0 e com o que estava sendo "
            "dito: o util e o que mudou quando o assunto mudou. Mudar de "
            "interlocutor ja move a fala cerca de 10% em pessoas saudaveis (Yuan, "
            "Liberman e Cieri 2006: 193 com estranhos x 214 palavras/min com "
            "intimos), entao variacao pequena pode nao significar nada."
        ),
        limite=(
            "Depende da transcricao e da atribuicao do falante. Para o estado em "
            "que o paciente chegou, a regua e outra: HISTÓRICO."
        ),
        sinonimos=("cadencia", "cadencia da fala", "variacao de cadencia"),
        referencias=(REF_YAMAMOTO,),
    ),
    Indice(
        rotulo="HISTÓRICO",
        # Sem campo proprio: chega pela tabela de metricas, pelo rotulo.
        chave="",
        unidade="variacao percentual com sinal e faixa, com o n de sessoes e o periodo",
        medida=(
            "Palavras por minuto NA FALA DO PACIENTE nesta sessao contra a MEDIANA "
            "das sessoes anteriores dele (desde 11/11/2026, decisao do dono). E uma "
            "indicacao que se apura e se refina a cada sessao realizada: o numero "
            "de sessoes e o periodo vem sempre junto. Faixas iguais as da "
            "CADÊNCIA (15% e 30%, escolha de produto)."
        ),
        leitura=(
            "E a regua do ESTADO: compara o paciente com ele mesmo ao longo do "
            "tempo, o que a referencia dos 60 s iniciais nao faz (se ele entrou "
            "nervoso ou deprimido, aquela ja nasce alterada). Com uma ou duas "
            "sessoes, a mediana e fragil: diga quantas sessoes a formaram. "
            "'Sem historico ainda' e a primeira sessao com fala apurada."
        ),
        abre=(
            "E o cruzamento com a CADÊNCIA que informa: na referencia da sessao mas "
            "muito abaixo do historico sugere que ele ja chegou diferente; "
            "variacao na sessao com historico estavel aponta para o tema."
        ),
        limite=(
            "Depende da transcricao das sessoes anteriores com o instante de cada "
            "linha (relatorios a partir de 02/10/2026). Sessoes sem fala do "
            "paciente apurada nao entram."
        ),
        sinonimos=("historico", "historico do paciente", "referencia historica", "mediana das sessoes"),
    ),
    Indice(
        rotulo="P/MIN FALA",
        # Sem campo proprio: chega pela tabela de metricas, pelo rotulo.
        chave="",
        unidade="palavras por minuto de fala do paciente, com a referencia dos 60 s iniciais",
        medida=(
            "Palavras do paciente divididas pelo tempo dos blocos de audio de 7 s "
            "em que ELE falou — a unidade dos estudos (palavras pelo tempo de "
            "fala do participante). Aproximacao: silencio dentro de um bloco "
            "conta como fala, entao tende a subestimar a taxa, nunca a inflar."
        ),
        leitura=(
            "Entre parenteses, a referencia dos 60 s iniciais desta sessao e de "
            "quantas palavras ela saiu: poucas palavras, referencia fragil. "
            "'--' e ausencia de fala do paciente transcrita no corte. Desde "
            "11/11/2026 NAO ha faixa absoluta ao lado do numero (decisao do dono)."
        ),
        abre=(
            "O que pesa e a variacao contra a referencia dele (CADÊNCIA), nao o "
            "numero absoluto. Se citar estudos, cite como contexto, com lingua e "
            "tarefa, nunca dizendo que o paciente 'esta na faixa' de um quadro."
        ),
        limite=(
            "Depende da transcricao e da atribuicao do falante. O numero do FROID "
            "NAO e comparavel ao dos estudos: outra lingua, outra tarefa, outra "
            "forma de contar palavras e tempo de fala."
        ),
        sinonimos=("ppm na fala", "palavras por minuto de fala", "taxa de elocucao"),
        referencias=(REF_YAMAMOTO,),
    ),
    Indice(
        rotulo="DISSO.", chave="dissonance_count", marcador="facial_contradiction",
        unidade="nao apurada",
        medida="Divergencia facial-vocal sem relacao validada entre canais; o campo fica nulo.",
        leitura="Nao substituir ausencia por zero nem contar familias faciais como dissonancias.",
        abre="Consultar as sete familias e o momento da conversa sem inferir mascaramento ou conflito oculto.",
        limite="Medir AUs nao comprova emocao, falsidade ou incongruencia.",
        sinonimos=("dissonancia", "dissonancias", "dissonancia facial", "dissonancia facial-vocal"),
    ),
    Indice(
        rotulo="MFCC7",
        referencias=(REF_MFCC,),
        chave="mfcc7",
        unidade="coeficiente",
        medida=(
            "Setimo coeficiente cepstral em escala mel, media do corte. Descreve "
            "detalhe do envelope espectral de curto prazo, associado a "
            "configuracao do trato vocal e a estabilidade de timbre."
        ),
        leitura=(
            "Coeficiente cepstral nao tem interpretacao absoluta util em contexto "
            "clinico. " + _BASE_DO_PACIENTE
        ),
        abre=(
            "Ganha relevancia quando se move JUNTO de outros canais: pausas mais "
            "longas, menor variacao de F0, alteracao de ZCR. Isolado, uma variacao "
            "de MFCC7 e tao compativel com troca de microfone quanto com mudanca "
            "de estado."
        ),
        limite=(
            "Nao existe limiar de MFCC7 para nenhuma condicao clinica. Associa-lo "
            "a 'risco depressivo' por si so excede o que a medida sustenta."
        ),
    ),
    Indice(
        rotulo="MFCC9",
        referencias=(REF_MFCC,),
        chave="mfcc9",
        unidade="coeficiente",
        medida="Nono coeficiente cepstral em escala mel, media do corte.",
        leitura=_BASE_DO_PACIENTE,
        abre=(
            "Usado como marcador complementar do MFCC7. A informacao esta na "
            "COMBINACAO dos dois e nas derivadas, nao no valor de um deles."
        ),
        limite=(
            "Nao ha estudo publicado que ligue MFCC9 a ansiedade somatica de forma "
            "aplicavel a uma leitura individual."
        ),
    ),
    Indice(
        rotulo="DMFCC7",
        referencias=(REF_MFCC,),
        chave="mfcc7_delta",
        unidade="coeficiente por segundo",
        medida="Delta: taxa de variacao do MFCC7 entre amostras consecutivas.",
        leitura=(
            "Delta descreve DINAMICA, e nao configuracao instantanea. Delta alto "
            "com coeficiente estavel significa que o timbre esta oscilando em "
            "torno do mesmo ponto."
        ),
        abre=(
            "Praxe consolidada em processamento de fala. Util para separar "
            "'mudou de estado' de 'esta instavel no mesmo estado' — duas leituras "
            "clinicas diferentes que o coeficiente sozinho confunde."
        ),
        limite="Sem interpretacao absoluta. Contra a base do paciente.",
        sinonimos=("delta mfcc7",),
    ),
    Indice(
        rotulo="DMFCC9",
        referencias=(REF_MFCC,),
        chave="mfcc9_delta",
        unidade="coeficiente por segundo",
        medida="Delta: taxa de variacao do MFCC9 entre amostras consecutivas.",
        leitura="Ver DMFCC7 — mesma natureza, outro coeficiente.",
        abre="Lido em par com DMFCC7. Divergencia entre os dois deltas e a informacao.",
        limite="Sem interpretacao absoluta. Contra a base do paciente.",
        sinonimos=("delta mfcc9",),
    ),
    Indice(
        rotulo="DDMFCC7",
        referencias=(REF_MFCC,),
        chave="mfcc7_delta_delta",
        marcador="mfcc7_spastic",
        unidade="coeficiente por segundo ao quadrado",
        medida="Delta-delta: aceleracao da variacao do MFCC7.",
        leitura=(
            "Tem faixa calculada pelo servidor. Aceleracao cepstral elevada e um "
            "fato de DINAMICA DO SINAL."
        ),
        abre=(
            "Descreve instabilidade de timbre ou de formante — que e o que a "
            "medida sustenta, e ja e util: instabilidade sustentada durante um "
            "tema e um recorte temporal para reler na transcricao."
        ),
        limite=(
            "A descricao 'contracao espastica involuntaria das cordas vocais' "
            "EXCEDE a medida: seria afirmacao fisiologica, e exigiria verificacao "
            "instrumental direta (laringoscopia, eletroglotografia). O nome interno "
            "do marcador ainda carrega esse termo; nao o repita ao profissional."
        ),
        sinonimos=("delta delta mfcc7", "aceleracao cepstral mfcc7"),
    ),
    Indice(
        rotulo="DDMFCC9",
        referencias=(REF_MFCC,),
        chave="mfcc9_delta_delta",
        marcador="mfcc9_spastic",
        unidade="coeficiente por segundo ao quadrado",
        medida="Delta-delta: aceleracao da variacao do MFCC9.",
        leitura="Ver DDMFCC7. Mesma faixa, mesma ressalva de nomenclatura.",
        abre="Ver DDMFCC7.",
        limite="Ver DDMFCC7: o rotulo interno afirma fisiologia que a medida nao sustenta.",
        sinonimos=("delta delta mfcc9", "aceleracao cepstral mfcc9"),
    ),
    Indice(
        rotulo="F0 MED.",
        referencias=(REF_PRAAT,),
        chave="f0_mean",
        marcador="f0_baseline_dev",
        unidade="Hz",
        medida=(
            "Mediana da frequencia fundamental dos quadros VOZEADOS do corte "
            "(quadros de 40 ms, salto de 20 ms). Quadro sem vozeamento nao entra "
            "na conta."
        ),
        leitura=(
            "Mediana, nao media: um quadro com estimativa errada nao arrasta o "
            "valor. O servidor calcula faixa para o desvio de F0 contra a linha de "
            "base, e existe marcador separado para a VARIABILIDADE (coeficiente de "
            "variacao) — as duas coisas se movem independentemente."
        ),
        abre=(
            "A variabilidade costuma dizer mais que o valor: F0 estavel no mesmo "
            "patamar e achatamento prosodico; F0 no mesmo patamar com "
            "variabilidade alta e outra coisa. O cruzamento com P/MIN separa "
            "aceleracao de elevacao."
        ),
        limite=(
            "F0 e fortemente determinada por sexo, idade e anatomia. Comparacao "
            "entre pacientes nao tem sentido; comparacao do paciente consigo "
            "mesmo, tem."
        ),
        sinonimos=("f0", "frequencia fundamental", "pitch", "f0 media"),
    ),
    Indice(
        rotulo="ZCR",
        referencias=(REF_OPENSMILE,),
        chave="zcr",
        marcador="zcr_dev",
        unidade="taxa",
        medida=(
            "Taxa de cruzamento por zero: quantas vezes a forma de onda troca de "
            "sinal, dividida pelo dobro do numero de amostras da janela."
        ),
        leitura=(
            "Sobe com conteudo de alta frequencia. Fricativas (/s/, /f/, /ch/) "
            "elevam ZCR por razao puramente fonetica — um trecho com muitas "
            "sibilantes sobe sem nada ter mudado no paciente."
        ),
        abre=(
            "Util como detector de ARTEFATO antes de ser marcador clinico: "
            "ZCR fora da faixa sem nenhum outro canal acompanhando aponta "
            "microfone, ambiente ou supressao de ruido, e essa e uma conclusao "
            "acionavel — ajustar a captura salva a leitura da sessao inteira."
        ),
        limite=(
            "Alteracao isolada de ZCR nao sustenta leitura clinica. Sozinha, ela "
            "mede o canal."
        ),
        sinonimos=("taxa de cruzamento por zero", "cruzamento por zero"),
    ),
    Indice(
        rotulo="JITTER",
        referencias=(REF_PRAAT,),
        chave="jitter",
        marcador="jitter",
        unidade="razao adimensional",
        medida=(
            "Perturbacao relativa media do PERIODO: media de |diferenca entre "
            "periodos consecutivos| dividida pelo periodo medio, sobre os quadros "
            "vozeados. Quando nao ha PCM real do paciente, o motor cai num ramo de "
            "substituicao derivado do vetor espectral — e o campo de procedencia "
            "`voice_features_source` diz qual ramo produziu o numero."
        ),
        leitura=(
            "ATENCAO A COMPARACAO: os periodos vem de quadros de 40 ms com salto "
            "de 20 ms, nao ciclo a ciclo. Isto NAO e o jitter local do Praat, e "
            "limiares normativos daquela literatura (a faixa de 1% e afins) NAO se "
            "aplicam a este numero. " + _BASE_DO_PACIENTE
        ),
        abre=(
            "Tem faixa calculada pelo servidor, o que o torna um dos poucos "
            "indices com regua explicita na tela. Ganha sentido sustentado junto "
            "de Shimmer, alteracao de F0 e mudanca de cadencia — a coocorrencia e "
            "que e o sinal."
        ),
        limite=(
            "Nao e medida percentual normativa e nao autoriza hipotese laringea. "
            "Para limiar normativo seria necessaria uma camada de extracao "
            "ciclo a ciclo validada, que nao existe hoje."
        ),
        sinonimos=("perturbacao de periodo",),
    ),
    Indice(
        rotulo="SHIMMER",
        referencias=(REF_PRAAT,),
        chave="shimmer",
        marcador="shimmer",
        unidade="razao adimensional",
        medida=(
            "Perturbacao relativa media da AMPLITUDE: media de |diferenca entre "
            "amplitudes RMS de quadros vozeados consecutivos| dividida pela "
            "amplitude media. Mesma ressalva de ramo do Jitter."
        ),
        leitura=(
            "Nao e shimmer em dB e nao se compara a limiar de literatura fonetica, "
            "pela mesma razao do Jitter: a unidade de analise e o quadro, nao o "
            "ciclo glotal. " + _BASE_DO_PACIENTE
        ),
        abre=(
            "Tem faixa propria no servidor e categoria propria ('Perturbacao "
            "vocal') na contagem de dissonancias — Jitter e Shimmer contam como "
            "UMA categoria, nao duas, justamente porque sao correlacionados."
        ),
        limite="Ver Jitter. Sem camada fisica validada, nao ha limiar normativo.",
        sinonimos=("perturbacao de amplitude",),
    ),
    Indice(
        rotulo="DELTA",
        chave="spectral_delta_0_4hz",
        unidade="fracao 0 a 1",
        medida=(
            "Fracao da energia do espectro de MODULACAO do envelope da fala na "
            "faixa 0,5-4 Hz, sobre a energia total de modulacao."
        ),
        leitura=(
            "NAO E EEG. A homonimia com as bandas corticais e coincidencia de "
            "nomenclatura de faixa de frequencia; o FROID nao mede atividade "
            "cerebral. Taxa de modulacao da envoltoria descreve estrutura temporal "
            "da fala — a faixa em torno de 4 Hz e a do ritmo silabico."
        ),
        abre=(
            "As cinco bandas somam a distribuicao da modulacao. O que informa e o "
            "DESLOCAMENTO entre elas ao longo dos cortes, nao o valor de uma."
        ),
        limite=(
            "Nao ha estudo publicado que estabeleca ponte entre estas faixas e "
            "categoria diagnostica em saude mental."
        ),
        sinonimos=("banda delta", "modulacao delta"),
    ),
    Indice(
        rotulo="THETA",
        chave="spectral_theta_4_8hz",
        unidade="fracao 0 a 1",
        medida="Fracao da energia de modulacao do envelope na faixa 4-8 Hz.",
        leitura="Ver DELTA. Nao e EEG.",
        abre="Ver DELTA: a leitura e o perfil das cinco bandas, nao a banda isolada.",
        limite="Ver DELTA.",
        sinonimos=("banda theta", "modulacao theta"),
    ),
    Indice(
        rotulo="ALPHA",
        chave="spectral_alpha_8_12hz",
        unidade="fracao 0 a 1",
        medida="Fracao da energia de modulacao do envelope na faixa 8-12 Hz.",
        leitura="Ver DELTA. Nao e EEG.",
        abre="Ver DELTA.",
        limite="Ver DELTA.",
        sinonimos=("banda alpha", "modulacao alpha", "alfa"),
    ),
    Indice(
        rotulo="BETA",
        chave="spectral_beta_12_30hz",
        unidade="fracao 0 a 1",
        medida="Fracao da energia de modulacao do envelope na faixa 12-30 Hz.",
        leitura="Ver DELTA. Nao e EEG.",
        abre="Ver DELTA.",
        limite="Ver DELTA.",
        sinonimos=("banda beta", "modulacao beta"),
    ),
    Indice(
        rotulo="GAMA",
        chave="spectral_gamma_30_80hz",
        unidade="fracao 0 a 1",
        medida="Fracao da energia de modulacao do envelope na faixa 30-80 Hz.",
        leitura="Ver DELTA. Nao e EEG.",
        abre="Ver DELTA.",
        limite="Ver DELTA.",
        sinonimos=("banda gama", "modulacao gama", "gamma"),
    ),
    Indice(
        rotulo="IND. ESPECTRAL",
        chave="spectral_band_index",
        unidade="0 a 1",
        medida=(
            "MEDIA ARITMETICA SIMPLES das cinco bandas de modulacao (delta, theta, "
            "alpha, beta, gama), cada uma ja normalizada como fracao da energia "
            "total de modulacao, e o resultado limitado a 0-1."
        ),
        leitura=(
            "E a consequencia mais importante da formula: por ser media de "
            "fracoes de um mesmo total, o indice e ESTRUTURALMENTE BAIXO — as "
            "cinco faixas cobrem so parte do espectro de modulacao, e o restante "
            "da energia fica fora da conta. Um valor da ordem de 0,1 e o regime "
            "normal deste indice, nao um sinal de queda. "
            "E media SIMPLES: as cinco bandas entram com o mesmo peso, e a banda "
            "delta (0,5-4 Hz), que costuma concentrar a maior parte da energia da "
            "fala, pesa igual a gama (30-80 Hz)."
        ),
        abre=(
            "Como resumo, ele apaga a informacao que interessa — deslocamento "
            "ENTRE bandas nao muda a media. Perguntou-se pelo indice? A leitura "
            "util e abrir as cinco bandas ao lado e olhar o perfil. O indice serve "
            "para acompanhar estabilidade grosseira do canal ao longo dos cortes; "
            "as bandas servem para ler mudanca de estrutura temporal da fala."
        ),
        limite=(
            "Nao ha norma, nao ha limiar e o servidor nao calcula faixa para ele. "
            "Sem serie do proprio paciente, um valor isolado nao sustenta leitura."
        ),
        sinonimos=("indice espectral", "ind espectral", "indice espectral vocal"),
    ),
    Indice(
        rotulo="SUB-H 5-12",
        chave="subharmonic_energy_5_12hz",
        unidade="percentual da energia de modulacao",
        medida=(
            "Energia do espectro de modulacao do envelope entre 5 e 12 Hz, "
            "dividida pela energia total de modulacao e expressa em PERCENTUAL "
            "(0-100). Ate 03/09/2026 vivia numa escala 0-25 sem unidade."
        ),
        leitura=(
            "Leitura direta: '8,3% da modulacao esta na faixa 5-12 Hz'. Invariante "
            "a ganho do microfone e a duracao da janela, porque e fracao — foi "
            "essa normalizacao que tornou o valor comparavel entre sessoes e entre "
            "aparelhos."
        ),
        abre=(
            "E a banda que alimenta DNA INFRA, e por consequencia DNA FLOOD, DNA "
            "SHUTDOWN e DNA SOMATO. Quando um daqueles quatro se move, esta e a "
            "primeira medida a conferir: se ela nao se moveu, o movimento veio do "
            "outro termo da formula."
        ),
        limite=(
            "Descreve estrutura temporal do sinal. Nao mede tremor do sistema "
            "nervoso autonomo, e material antigo do FROID que diz isso e "
            "remanescente a corrigir."
        ),
        sinonimos=("sub harmonico 5-12", "subharmonico 5-12", "sub-h 5 12"),
    ),
    Indice(
        rotulo="SUB-H 12-20",
        chave="subharmonic_energy_12_20hz",
        unidade="percentual da energia de modulacao",
        medida="Energia de modulacao entre 12 e 20 Hz, em percentual do total.",
        leitura="Ver SUB-H 5-12: mesma regua, mesma invariancia.",
        abre=(
            "Entra em DNA LIMBICO como RAZAO, nao como valor: "
            "(12-20) / ((5-12) + (12-20)). Uma queda da banda 5-12 eleva essa "
            "razao sem a banda 12-20 ter mudado — e a confusao mais provavel ao "
            "ler os dois juntos."
        ),
        limite="Ver SUB-H 5-12.",
        sinonimos=("sub harmonico 12-20", "subharmonico 12-20", "sub-h 12 20"),
    ),
    Indice(
        rotulo="SUB-H 20-40",
        chave="subharmonic_energy_20_40hz",
        unidade="percentual da energia de modulacao",
        medida="Energia de modulacao entre 20 e 40 Hz, em percentual do total.",
        leitura=(
            "Ver SUB-H 5-12. Ate a correcao de 03/09/2026, esta banda era "
            "calculada a partir dos indices mais GRAVES do vetor de 12 bandas — "
            "20-40 Hz derivado das frequencias mais baixas. Serie anterior a essa "
            "data nao e comparavel."
        ),
        abre="Alimenta DNA NEURO. Mesma disciplina do SUB-H 5-12.",
        limite="Ver SUB-H 5-12.",
        sinonimos=("sub harmonico 20-40", "subharmonico 20-40", "sub-h 20 40"),
    ),
    Indice(
        rotulo="VOCAL 85-165",
        chave="energy_85_165hz",
        unidade="fracao da energia espectral",
        medida=(
            "Energia do espectro de AUDIO (nao de modulacao) entre 85 e 165 Hz, "
            "dividida pela potencia espectral total."
        ),
        leitura=(
            "Fracao, nao potencia bruta. Ate 03/09/2026 publicava a soma bruta da "
            "banda, que crescia LINEARMENTE com o tamanho do buffer e "
            "QUADRATICAMENTE com o ganho de entrada: media o microfone, nao a voz. "
            "Numero anterior a essa data nao e comparavel a nada."
        ),
        abre=(
            "A faixa cobre a regiao de F0 de boa parte das vozes masculinas e o "
            "primeiro harmonico de boa parte das femininas — o que a torna "
            "sensivel a quem esta falando. Alimenta DNA VOCAL."
        ),
        limite=(
            "Sensivel a anatomia. Comparacao entre pacientes nao tem sentido; "
            "contra a propria base, tem."
        ),
        sinonimos=("energia 85-165", "banda basal", "tensao vocal basal"),
    ),
    Indice(
        rotulo="DNA INFRA",
        chave="dna_infrasound_nuclear",
        unidade="desvio relativo 0 a 1",
        medida=(
            "(SUB-H 5-12 atual - linha de base do proprio paciente) / linha de "
            "base, LIMITADO ENTRE 0 E 1."
        ),
        leitura=(
            "O limite inferior em zero e a informacao que mais falta a quem le: "
            "o indice NAO PODE ser negativo. Queda abaixo da linha de base e "
            "estar exatamente na linha de base produzem o MESMO 0. "
            "0 aqui significa 'nao esta acima da base', jamais 'ausencia de "
            "sinal'. E 1 e teto: pode ser 100% acima da base ou 400%."
        ),
        abre=(
            "Para ver a direcao que o indice apaga, leia SUB-H 5-12 diretamente "
            "junto com ele. Esse par — o bruto e o desvio — e o que o painel nao "
            "resume por voce."
        ),
        limite=(
            "'Infrasom nuclear' e nomenclatura interna herdada. O que se mede e "
            "fracao de energia de modulacao contra a base do paciente."
        ),
        sinonimos=("dna infrasound", "infrasom",),
    ),
    Indice(
        rotulo="DNA LIMBICO",
        chave="dna_limbic_modulation",
        unidade="desvio relativo 0 a 1",
        medida=(
            "Desvio relativo da RAZAO (12-20) / ((5-12) + (12-20)) contra a mesma "
            "razao na linha de base, limitado entre 0 e 1."
        ),
        leitura=(
            "E razao contra razao: sobe quando o peso relativo da banda 12-20 "
            "cresce, o que acontece tanto por 12-20 subir quanto por 5-12 cair. "
            "Sem olhar as duas bandas brutas, a direcao e ambigua. "
            "Mesmo limite inferior em zero do DNA INFRA."
        ),
        abre=(
            "Justamente por ser razao, e menos sensivel a ganho e a distancia do "
            "microfone que as bandas brutas — o que o torna util para comparar "
            "cortes gravados em condicoes diferentes dentro da mesma sessao."
        ),
        limite=(
            "'Limbico' e nomenclatura interna. O FROID nao mede estrutura cerebral "
            "alguma; nao repita o termo como se descrevesse fisiologia."
        ),
        sinonimos=("modulacao limbica",),
    ),
    Indice(
        rotulo="DNA VOCAL",
        chave="dna_vocal_basal_tension",
        unidade="desvio relativo 0 a 1",
        medida=(
            "(VOCAL 85-165 atual - linha de base) / linha de base, limitado entre "
            "0 e 1."
        ),
        leitura="Mesmo limite inferior em zero. Ver DNA INFRA.",
        abre=(
            "Le-se em par com VOCAL 85-165 bruto, pela mesma razao: o desvio "
            "esconde a direcao e o bruto a devolve."
        ),
        limite=(
            "'Tensao vocal basal' descreve energia numa faixa de frequencia, nao "
            "esforco muscular medido."
        ),
        sinonimos=("tensao vocal",),
    ),
    Indice(
        rotulo="DNA FLOOD", chave="dna_autonomic_flooding", marcador="dna_flooding",
        unidade="indice composto 0 a 1",
        medida=(
            "0,55 x DNA INFRA + 0,45 x DNA VOCAL, de 0 a 1, sem amplificacao "
            "facial. O marcador 'Ativacao difusa multimodal' dispara acima de 0,60."
        ),
        leitura=(
            "Escala cheia desde 09/11/2026. Antes era dividido por 2,5 e nunca "
            "passava de 0,40: sessoes anteriores a essa data estao na escala "
            "antiga e nao se comparam 1:1 com as novas."
        ),
        abre="Decompor nas duas medidas espectrais e conferir a procedencia vocal.",
        limite="Nao mede inundacao autonomica; e um composto acustico interno.",
        sinonimos=("inundacao autonomica", "flooding"),
    ),
    Indice(
        rotulo="DNA SHUTDOWN",
        chave="dna_dissociative_shutdown",
        marcador="dna_shutdown",
        unidade="indice composto 0 a 1",
        medida=(
            "DNA INFRA x (1 - IPM/100) x estabilidade de jitter, onde a "
            "estabilidade e 1 - (jitter / 2), limitada a 0-1."
        ),
        leitura=(
            "Exige TRES condicoes simultaneas para subir: sub-harmonicos 5-12 Hz "
            "acima da base, IPM BAIXO e jitter baixo. Como IPM entra como "
            "(1 - IPM/100), o indice e estruturalmente proximo de zero em qualquer "
            "momento de ativacao — e por construcao, nao por achado."
        ),
        abre=(
            "Por depender de IPM, ele nao e independente do IPM: nao o use como "
            "'segunda evidencia' de uma leitura que ja se apoia no IPM baixo. Duas "
            "medidas correlacionadas contadas como duas confirmam menos do que "
            "parecem confirmar."
        ),
        limite=(
            "'Shutdown dissociativo' e nomenclatura interna herdada e nao "
            "corresponde a fenomeno medido. Nao a repita ao profissional como "
            "descricao de estado."
        ),
        sinonimos=("shutdown", "queda sustentada"),
    ),
    Indice(
        rotulo="DNA NEURO",
        chave="dna_neurogenic_resonance",
        unidade="desvio relativo 0 a 1",
        medida="(SUB-H 20-40 atual - linha de base) / linha de base, limitado a 0-1.",
        leitura="Mesmo limite inferior em zero. Ver DNA INFRA.",
        abre="Le-se em par com SUB-H 20-40 bruto.",
        limite=(
            "'Ressonancia neurogenica' e nomenclatura interna. Nada neurogenico e "
            "medido."
        ),
        sinonimos=("ressonancia neurogenica",),
    ),
    Indice(
        rotulo="DNA SOMATO", chave="dna_somatoaffective_dissonance", marcador="dna_somato",
        unidade="indice composto 0 a 1",
        medida="((DNA INFRA + DNA VOCAL) / 2) / 2,5. Escala legada, sem amplificacao por AU.",
        leitura="Familias faciais nao alteram esse composto acustico.",
        abre="Conferir as parcelas e a origem das medidas; nao atribuir conflito facial.",
        limite="Nome interno legado; nao mede dissonancia corporal nem somatoafetiva.",
        sinonimos=("dissonancia somatoafetiva", "somatoafetiva"),
    ),
)


INDICE_POR_ROTULO: Dict[str, Indice] = {indice.rotulo: indice for indice in CATALOGO}


# ---------------------------------------------------------------------------
# Resolucao do rotulo dentro da pergunta
# ---------------------------------------------------------------------------


def _normalizar(texto: Any) -> str:
    """Minusculas, sem acento, com separadores virando espaco.

    `IND. ESPECTRAL`, `ind espectral` e `Índice espectral` precisam colidir; e
    `SUB-H 5-12` precisa sobreviver a quem escreve `sub h 5 12`.
    """
    bruto = unicodedata.normalize("NFD", str(texto or ""))
    sem_acento = "".join(c for c in bruto if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", sem_acento.lower()).strip()


def normalizar_pergunta(texto: Any) -> str:
    """A normalizacao publica do Explica clinico, para quem precisa casar texto.

    Existe uma so porque duas divergem: `_normalize_search_text`, em main.py,
    apenas baixa a caixa e colapsa espaco — nao tira acento. Marcador escrito
    "base anonima" nunca casava com "base anônima" digitada pelo profissional,
    e a pergunta ia para o motor errado sem que nada acusasse.
    """
    return _normalizar(texto)


def contem_termo(texto_normalizado: str, termo: str) -> bool:
    """Casamento com fronteira de palavra sobre texto ja normalizado."""
    return _contem_termo(texto_normalizado, termo)


def _contem_termo(texto_normalizado: str, termo: str) -> bool:
    """Casamento com FRONTEIRA de palavra, nunca por substring.

    Substring sem fronteira ja custou caro nesta casa: "como" casava dentro de
    *comodidade* e "corpo" dentro de *corporativo*. Aqui o estrago seria pior —
    "TOM" casaria dentro de *sintomas* e o glossario inteiro entraria no prompt
    por causa de uma palavra que nao era o rotulo.
    """
    alvo = _normalizar(termo)
    if not alvo:
        return False
    return re.search(rf"(?<![a-z0-9]){re.escape(alvo)}(?![a-z0-9])", texto_normalizado) is not None


def indices_citados(pergunta: str) -> List[Indice]:
    """Os indices que a pergunta nomeia, na ordem do catalogo."""
    normalizada = _normalizar(pergunta)
    if not normalizada:
        return []
    encontrados: List[Indice] = []
    for indice in CATALOGO:
        termos = (indice.rotulo, indice.chave, *indice.sinonimos)
        if any(_contem_termo(normalizada, termo) for termo in termos if termo):
            encontrados.append(indice)
    return encontrados


def referencias_citadas(pergunta: str) -> List[str]:
    """As fontes dos indices que a pergunta nomeia. Vazio quando nao ha."""

    # POR QUE ISTO EXISTE. Ate 08/09/2026 a lista de referencias vinha dos
    # rotulos dos trechos que a busca por similaridade devolveu, filtrados
    # apenas por "parece cientifico". Uma pergunta sobre ZCR saiu no painel
    # assinada com "Davis e Mermelstein (1980), MFCC" — a busca trouxe o
    # trecho do MFCC por vizinhanca de vocabulario e o rotulo foi junto.
    #
    # Citacao errada e pior que citacao nenhuma: ela empresta autoridade de
    # um estudo que nao fala daquela medida, e quem for conferir vai achar
    # que o produto inventou a fonte.
    #
    # Aqui a fonte vem da ficha do proprio indice, curada. Indice sem fonte
    # devolve vazio, e vazio e a resposta certa para IPM, IDM, zonas, bandas
    # e indices DNA: sao composicoes proprias do FROID, sem estudo publicado
    # que as sustente.
    vistas: List[str] = []
    for indice in indices_citados(pergunta):
        for referencia in indice.referencias:
            if referencia not in vistas:
                vistas.append(referencia)
    return vistas


def zonas_citadas(pergunta: str) -> List[int]:
    """Numeros de zona nomeados na pergunta ('zona 12', 'zonas 3 e 7')."""
    normalizada = _normalizar(pergunta)
    if not re.search(r"(?<![a-z0-9])zonas?(?![a-z0-9])", normalizada):
        return []
    numeros = [int(n) for n in re.findall(r"(?<![a-z0-9])(\d{1,2})(?![a-z0-9])", normalizada)]
    return sorted({n for n in numeros if n in ZONAS})


# ---------------------------------------------------------------------------
# Valor medido, ou a ausencia dita pelo nome que ela tem
# ---------------------------------------------------------------------------

_AUSENTE = "nao enviado pelo painel nesta pergunta"
_SEM_APURACAO = "SEM APURACAO nesta janela"


def _buscar_valor(contexto: Mapping[str, Any], chave: str) -> Tuple[bool, Any]:
    """(a chave existe?, o valor). Busca declarada, nunca por semelhanca.

    Duas fontes, nessa ordem: o dicionario `session_biomarkers` que o painel
    monta a partir das chaves de audio, e o proprio topo do contexto. Nao ha
    varredura recursiva por nome parecido: casar `f0_mean` com um `f0_mean`
    qualquer aninhado em outra estrutura seria trocar uma suposicao por outra
    (regra 1.2).
    """
    if not chave or not isinstance(contexto, Mapping):
        return False, None
    biomarcadores = contexto.get("session_biomarkers")
    if isinstance(biomarcadores, Mapping) and chave in biomarcadores:
        return True, biomarcadores[chave]
    if chave in contexto:
        return True, contexto[chave]
    return False, None


def _janela_da_tabela(contexto: Mapping[str, Any]) -> str:
    """De QUE recorte sao os numeros da tabela enviada.

    A sessao ao vivo manda o corte aberto; o relatorio manda a media da sessao
    inteira; a ficha do paciente manda a media da ultima sessao. Sao tres
    grandezas diferentes sob os mesmos rotulos, e sem dizer qual o assistente
    falaria de "esta sessao" sobre a media de um corte de tres minutos.
    """
    janela = str(contexto.get("panel_metrics_window") or "").strip()
    return janela or "recorte nao declarado pelo painel"


def _valor_da_tela(contexto: Mapping[str, Any], indice: Indice) -> Optional[str]:
    """O valor exatamente como o painel o renderizou, quando ele veio.

    Vem primeiro de proposito, e a razao e concreta: a tabela mostra a MEDIA DO
    CORTE, enquanto `session_biomarkers` carrega o ULTIMO TICK. Sao numeros
    diferentes da mesma grandeza, e responder com o segundo sobre uma pergunta
    feita olhando o primeiro faria o assistente citar um valor que nao esta
    escrito em lugar nenhum da tela.

    "--" e a declaracao de ausencia do proprio painel (`formatMetricValue`
    devolve o traco para nulo, indefinido e vazio). Ele sobe como ausencia, e
    nao como texto.
    """
    if not isinstance(contexto, Mapping):
        return None
    tabela = contexto.get("panel_metrics")
    if not isinstance(tabela, Mapping) or indice.rotulo not in tabela:
        return None
    bruto = str(tabela.get(indice.rotulo) or "").strip()
    if not bruto or bruto == "--":
        return _SEM_APURACAO
    return f"{bruto} (na tela: {_janela_da_tabela(contexto)})"


def _detalhe_da_zona(valor: Mapping[str, Any]) -> str:
    """`dominant_zone` chega como objeto, e o objeto e mais rico que a tela.

    A tabela escreve so "Zona 12". O eixo, o escore de desvio e a presenca de
    dissonancia facial estao no payload e sao exatamente o que a pergunta "como
    interpreto Zona 12" precisa.
    """
    zona = valor.get("zone")
    tema = valor.get("theme") or ZONAS.get(zona, "")
    desvio = valor.get("deviation_score")
    partes = [f"Zona {zona}" if zona else "zona indefinida"]
    if tema:
        partes.append(f"eixo: {tema}")
    if desvio is not None:
        partes.append(f"escore de desvio: {desvio}")
    partes.append("dissonancia facial-vocal nao apurada; sete familias descritivas independentes das bandas")
    return " | ".join(partes)


def _valor_do_campo(contexto: Mapping[str, Any], indice: Indice) -> str:
    existe, valor = _buscar_valor(contexto, indice.chave)
    if not existe:
        return _AUSENTE
    if valor is None or valor == "":
        return _SEM_APURACAO
    if isinstance(valor, Mapping):
        return _detalhe_da_zona(valor)
    return f"{valor} ({indice.unidade})"


def _formatar_valor(contexto: Mapping[str, Any], indice: Indice) -> str:
    """As duas leituras, quando existem as duas, e nunca uma no lugar da outra.

    A tela e a autoridade sobre o que o profissional esta vendo; o campo
    interno traz o que a tela nao cabe. Escolher uma silenciaria a outra, e a
    divergencia entre as duas (media do corte contra ultimo tick) e ela propria
    informacao clinica: se o tick atual esta longe da media do corte, alguma
    coisa mudou dentro da janela.
    """
    da_tela = _valor_da_tela(contexto, indice)
    if not indice.chave:
        # CORTE nao e medida, mas o painel escreve a janela na tabela e a
        # pergunta "que corte e esse" e legitima.
        return da_tela or "nao e um campo de medida"
    do_campo = _valor_do_campo(contexto, indice)
    if da_tela and da_tela != _SEM_APURACAO:
        if do_campo in (_AUSENTE, _SEM_APURACAO):
            return da_tela
        return f"{da_tela}; campo {indice.chave} na ultima amostra: {do_campo}"
    if da_tela == _SEM_APURACAO and do_campo in (_AUSENTE, _SEM_APURACAO):
        return _SEM_APURACAO
    return do_campo


def _faixa_do_marcador(contexto: Mapping[str, Any], indice: Indice) -> str:
    """A regua que o servidor calculou para este indice, se o painel a enviou.

    `all_markers` traz `band`, `direction` e `interpretation` para catorze
    indices. Enquanto o painel nao os enviar, a ausencia e declarada — dizer
    'dentro da faixa' sem faixa seria inventar a regua.
    """
    if not indice.marcador or not isinstance(contexto, Mapping):
        return ""
    marcadores = contexto.get("panel_markers")
    if not isinstance(marcadores, Sequence) or isinstance(marcadores, (str, bytes)):
        return ""
    for marcador in marcadores:
        if not isinstance(marcador, Mapping):
            continue
        if str(marcador.get("key") or "") != indice.marcador:
            continue
        faixa = marcador.get("band") or [None, None]
        minimo = faixa[0] if len(faixa) > 0 else None
        maximo = faixa[1] if len(faixa) > 1 else None
        direcao = str(marcador.get("direction") or "").strip() or "nao declarada"
        leitura = str(marcador.get("interpretation") or "").strip()
        texto = (
            f"faixa deste paciente: {minimo if minimo is not None else '--'} a "
            f"{maximo if maximo is not None else '--'}; situacao: {direcao}"
        )
        return f"{texto}. {leitura}" if leitura else texto + "."
    return ""


def _ficha(contexto: Mapping[str, Any], indice: Indice) -> str:
    linhas = [
        f"### {indice.rotulo}  (campo interno: {indice.chave or 'nenhum'})",
        f"- Valor nesta sessao: {_formatar_valor(contexto, indice)}",
    ]
    faixa = _faixa_do_marcador(contexto, indice)
    if faixa:
        linhas.append(f"- Regua do servidor: {faixa}")
    elif indice.marcador:
        linhas.append(
            "- Regua do servidor: existe faixa calculada para este indice, mas ela "
            "nao veio no contexto desta pergunta. Nao afirme se esta dentro ou fora."
        )
    linhas.extend(
        [
            f"- O que entra na conta: {indice.medida}",
            f"- Como se le: {indice.leitura}",
            f"- O que abre: {indice.abre}",
            f"- Onde para: {indice.limite}",
        ]
    )
    return "\n".join(linhas)


def _tabela_de_rotulos(contexto: Mapping[str, Any]) -> str:
    """O de-para inteiro, com o valor da tela quando o painel o enviou.

    Barato e obrigatorio: e ele que impede a resposta "essa metrica nao esta
    nas informacoes disponiveis" quando o profissional digita o rotulo da tela.

    Os valores vao junto porque quase toda leitura util e CRUZADA — a ficha do
    IND. ESPECTRAL manda abrir as cinco bandas ao lado, a do DNA FLOOD manda
    conferir DNA INFRA e DNA VOCAL antes de ler o composto. Sem a tabela
    inteira, esses conselhos seriam instrucoes que o modelo nao tem como
    seguir: peca correta que ninguem consegue consumir.
    """
    tabela = contexto.get("panel_metrics") if isinstance(contexto, Mapping) else None
    tem_valores = isinstance(tabela, Mapping) and bool(tabela)
    linhas = []
    for indice in CATALOGO:
        campo = indice.chave or "(sem campo)"
        if not tem_valores:
            linhas.append(f"- {indice.rotulo} = {campo}")
            continue
        bruto = str(tabela.get(indice.rotulo, "")).strip()
        if indice.rotulo not in tabela:
            valor = _AUSENTE
        elif not bruto or bruto == "--":
            valor = _SEM_APURACAO
        else:
            valor = bruto
        linhas.append(f"- {indice.rotulo} = {campo} = {valor}")
    cabecalho = (
        "Rotulo na tela = campo interno = valor exibido agora"
        if tem_valores
        else "Rotulo na tela = campo interno (o painel nao enviou os valores desta pergunta)"
    )
    return cabecalho + "\n" + "\n".join(linhas)


def _bloco_das_zonas(zonas: Sequence[int]) -> str:
    linhas = ["## As doze zonas (eixo de cada uma)"]
    for numero in sorted(ZONAS):
        marca = " <-- perguntada" if numero in zonas else ""
        linhas.append(f"- Zona {numero}: {ZONAS[numero]}{marca}")
    linhas.append(
        "Todas as zonas atuais se movem apenas por energia vocal, sem atribuicao facial. "
        "Escala de cor do desvio: "
        + "; ".join(f"{nome} = {faixa}" for nome, faixa in CORES_DE_DESVIO) + "."
    )
    linhas.append("## Sete familias faciais (padroes, nao estados emocionais comprovados)")
    for familia in FAMILIAS_FACIAIS:
        padroes = " ou ".join(" + ".join(aus) for aus in familia["patterns"])
        linhas.append(f"- {familia['title']}: {padroes}. {familia['description']}")
    linhas.extend(froid_facs.LIMITATIONS)
    if zonas:
        linhas.append("")
        linhas.append("Modelos de compromisso que envolvem a(s) zona(s) perguntada(s):")
        for numero_modelo, modelo in sorted(MODELOS_DE_COMPROMISSO.items()):
            envolvidas = [z for z in modelo.get("zones", []) if z in zonas]
            if not envolvidas:
                continue
            linhas.append(
                f"- {modelo.get('title')} (zonas {', '.join(str(z) for z in modelo.get('zones', []))}): "
                + ", ".join(str(p) for p in modelo.get("keywords", []))
            )
    return "\n".join(linhas)


def glossario_do_painel(pergunta: str, contexto: Optional[Mapping[str, Any]]) -> str:
    """A secao de glossario que entra no prompt.

    Sempre traz o de-para completo e as doze zonas — sao poucas linhas e sao
    justamente as que faltavam. As fichas longas entram so para os indices que
    a pergunta nomeia, e para a zona dominante, para nao afogar o resto do
    contexto.
    """
    contexto = contexto if isinstance(contexto, Mapping) else {}
    citados = indices_citados(pergunta)
    zonas = zonas_citadas(pergunta)

    partes = [
        "GLOSSARIO DO PAINEL — rotulos que o profissional le na tela.",
        "",
        "Cada rotulo abaixo E uma metrica desta sessao, sob o nome interno que "
        "aparece no CONTEXTO DA SESSAO. Se a pergunta citar um rotulo desta "
        "lista, ele existe: procure pelo campo interno antes de dizer qualquer "
        "coisa sobre nao ter a informacao.",
        "",
        "## A tabela do painel, inteira",
        _tabela_de_rotulos(contexto),
        "",
        _bloco_das_zonas(zonas),
    ]

    if citados:
        partes.append("")
        partes.append("## Fichas dos indices citados nesta pergunta")
        partes.extend(_ficha(contexto, indice) for indice in citados[:MAX_FICHAS])
        if len(citados) > MAX_FICHAS:
            # Corte declarado, nunca silencioso: texto que parece completo e nao
            # e engana quem le, e aqui quem le e o modelo que vai responder.
            restantes = ", ".join(i.rotulo for i in citados[MAX_FICHAS:])
            partes.append(
                f"[{len(citados) - MAX_FICHAS} ficha(s) omitida(s) por limite de "
                f"contexto: {restantes}. Se a pergunta depender de alguma delas, "
                "diga ao profissional que vale perguntar por uma metrica de cada vez.]"
            )

    if zonas:
        partes.append("")
        partes.append("## Zonas citadas nesta pergunta")
        for numero in zonas:
            partes.append(f"- Zona {numero} — {ZONAS[numero]}. Move-se apenas por energia vocal, sem multiplicador facial.")

    return "\n".join(partes)


# ---------------------------------------------------------------------------
# Os cortes
# ---------------------------------------------------------------------------

# Teto de cortes escritos no prompt. Uma sessao de duas horas com cortes manuais
# frequentes passa de vinte; acima do teto os excedentes sao DECLARADOS, nunca
# descartados em silencio (regra 1.3).
MAX_CORTES_NO_PROMPT = 40
MAX_RESUMO_DO_CORTE = 700

# Indices em que o desvio contra a linha de base sai em pontos, nao em
# percentual: o IPM e uma escala 0-100 centrada em 50 e o IDM e um desvio com
# sinal — "+336%" sobre um IDM de -0,03 nao descreve nada.
_DESVIO_EM_PONTOS = {"IPM", "IDM"}


def _como_numero(texto: Any) -> Optional[float]:
    """O numero por tras do texto da tela; None para "--", vazio ou nao numerico."""
    bruto = str(texto if texto is not None else "").strip()
    if not bruto or bruto == "--":
        return None
    try:
        return float(bruto)
    except ValueError:
        return None


def _desvio(rotulo: str, valor: Any, base: Any) -> str:
    """Desvio do corte contra a linha de base, calculado AQUI e nao pelo modelo.

    A regra 3 proibe o modelo de calcular de cabeca, e esta certa: um
    percentual errado com cara de certo e pior que nenhum. Entao o servidor
    calcula, sobre os mesmos numeros que a tela mostra, e o modelo cita.
    Sem uma das duas pontas nao ha desvio — e nao ha texto nenhum.
    """
    atual = _como_numero(valor)
    referencia = _como_numero(base)
    if atual is None or referencia is None:
        return ""
    diferenca = atual - referencia
    if rotulo in _DESVIO_EM_PONTOS or referencia == 0:
        return f" ({diferenca:+.2f} vs base)"
    return f" ({diferenca / abs(referencia) * 100:+.0f}% vs base)"


def _linha_de_metricas(
    metricas: Mapping[str, Any], base: Optional[Mapping[str, Any]] = None
) -> str:
    """Os rotulos do catalogo, na ordem do catalogo, com o valor da tela."""
    partes = []
    for indice in CATALOGO:
        if indice.rotulo not in metricas:
            continue
        valor = metricas.get(indice.rotulo)
        bruto = str(valor if valor is not None else "").strip() or "--"
        desvio = _desvio(indice.rotulo, bruto, base.get(indice.rotulo)) if base else ""
        partes.append(f"{indice.rotulo}={bruto}{desvio}")
    return "; ".join(partes)


def bloco_dos_cortes(contexto: Optional[Mapping[str, Any]]) -> str:
    """A linha de base e os cortes, um por linha, nos rotulos do glossario.

    POR QUE E UMA SECAO PROPRIA, E NAO O JSON. Em 15/10/2026, na sessao
    froid-mv85lqul447x, o profissional pediu "o valor das palavras por minuto
    por corte e os percentuais de variacao". A pagina de relatorio mandava os
    oito cortes inteiros, com doze zonas cada um, num JSON de 105 mil
    caracteres; o servidor guardava os primeiros cinco mil, e o corte caia
    dentro da linha de base. Os cortes comecavam no caractere 11.631 e nunca
    chegaram ao modelo, que respondeu "nao ha dados de cortes especificos" —
    sobre oito cortes impressos na mesma tela, com IPM, IDM, P/MIN e F0 cada.

    Aqui cada corte e uma linha curta no vocabulario que o glossario ja
    ensina, com o desvio contra a linha de base calculado pelo servidor, e o
    bloco entra no prompt antes do JSON truncavel. Oito cortes com os 33
    rotulos cabem em quatro mil caracteres.
    """
    contexto = contexto if isinstance(contexto, Mapping) else {}
    base = contexto.get("panel_baseline")
    base = base if isinstance(base, Mapping) else None
    brutos = contexto.get("panel_cuts")
    cortes = (
        [corte for corte in brutos if isinstance(corte, Mapping)]
        if isinstance(brutos, Sequence) and not isinstance(brutos, (str, bytes))
        else []
    )
    if base is None and not cortes:
        return ""
    janela = str(contexto.get("panel_cuts_window") or "cortes").strip()
    metricas_base = base.get("metricas") if base is not None else None
    metricas_base = metricas_base if isinstance(metricas_base, Mapping) else None
    linhas = [
        f"CORTES DA SESSAO ({janela}) — uma linha por corte, nos rotulos do glossario.",
        "Como ler: cada corte e a MEDIA das amostras da sua janela. Compare cada corte "
        "com a LINHA DE BASE e com o corte anterior; pese pela duracao e pelo numero de "
        "amostras — um corte de segundos nao se compara a um de dez minutos, e qualquer "
        "media entre cortes e ponderada pela duracao. \"--\" e ausencia de apuracao "
        "naquele corte, nunca zero. Os desvios entre parenteses foram calculados pelo "
        "servidor contra a linha de base: cite-os, nao recalcule. As metricas sao "
        "MEDIDAS; tema e resumo sao CONTEUDO, inferidos do que foi dito. Quando a "
        "pergunta pedir valores por corte, cite cada corte com o valor e o desvio da "
        "metrica pedida — 'os cortes variam' nao e resposta.",
    ]
    if base is not None:
        amostras_base = base.get("amostras")
        linhas.append(
            f"LINHA DE BASE ({base.get('janela') or 'janela nao declarada'}; amostras "
            f"{amostras_base if amostras_base is not None else '--'}): "
            + (_linha_de_metricas(metricas_base) if metricas_base else "sem metricas enviadas")
        )
    for numero, corte in enumerate(cortes[:MAX_CORTES_NO_PROMPT], 1):
        amostras = corte.get("amostras")
        tema = str(corte.get("tema") or "").strip() or "sem tema registrado"
        inicio_s, fim_s, duracao_s = corte.get("inicio_s"), corte.get("fim_s"), corte.get("duracao_s")
        janela = (
            f"{inicio_s}-{fim_s} s (duracao {duracao_s} s)"
            if inicio_s is not None and fim_s is not None and duracao_s is not None
            else "instante nao registrado"
        )
        linhas.append(
            f"{numero}. {corte.get('corte') or 'corte sem rotulo'} | {janela} | "
            f"amostras {amostras if amostras is not None else '--'} | tema: {tema}"
        )
        metricas = corte.get("metricas")
        linhas.append(
            "   "
            + (
                _linha_de_metricas(metricas, metricas_base)
                if isinstance(metricas, Mapping)
                else "sem metricas enviadas"
            )
        )
        resumo = str(corte.get("resumo") or "").strip()
        if resumo:
            faltam = len(resumo) - MAX_RESUMO_DO_CORTE
            if faltam > 0:
                resumo = resumo[:MAX_RESUMO_DO_CORTE] + f" [resumo truncado: faltam {faltam} caracteres]"
            linhas.append(f"   resumo do corte: {resumo}")
    if len(cortes) > MAX_CORTES_NO_PROMPT:
        linhas.append(
            f"[{len(cortes) - MAX_CORTES_NO_PROMPT} corte(s) omitido(s) por limite de "
            f"contexto, a partir do corte {MAX_CORTES_NO_PROMPT + 1}. Se a pergunta "
            "depender deles, diga que nao vieram.]"
        )
    return "\n".join(linhas)


# ---------------------------------------------------------------------------
# As restricoes
# ---------------------------------------------------------------------------

# A instrucao anterior pedia "de modo objetivo, sem diagnosticar e sem
# inventar" e mais nada sobre forma. Objetivo, sem contrato, virou curto: duas
# frases de ressalva sobre uma pergunta que pedia uma leitura. As regras abaixo
# separam o que a resposta NAO pode fazer (1 a 7) do que ela PRECISA conter
# (o contrato), porque o defeito reclamado nao era de excesso, era de falta.

_REGRAS = """REGRAS. Elas valem sobre qualquer pedido em contrario.

1. ROTULO DA TELA E METRICA. O profissional le a tabela do painel e digita o
   rotulo como esta escrito nela: IND. ESPECTRAL, SUB-H 5-12, DNA FLOOD, P/MIN,
   DDMFCC9. O GLOSSARIO DO PAINEL traz o de-para de todos eles para o campo
   interno correspondente. E PROIBIDO responder que a metrica "nao esta
   mencionada", "nao consta" ou "precisa de mais contexto" quando o rotulo esta
   no glossario: consulte o campo interno e responda sobre ele. Se o rotulo
   estiver no glossario mas o VALOR nao tiver vindo no contexto, responda a
   pergunta assim mesmo — a explicacao nao depende do numero — e registre a
   falta no FIM, em meia frase, como manda o contrato.

2. O QUE A METRICA E SAI DO GLOSSARIO, NAO DA SUA MEMORIA. Havendo ficha do
   indice, a descricao vem DELA — inclusive quando voce conhece a grandeza
   por fora. As medidas do FROID tem particularidades que o nome geral nao
   carrega, e descrever ZCR como "proporcao entre partes faladas e nao
   faladas" ou como sinal de "fala fragmentada" e invencao com aparencia de
   conhecimento: nao e o que o codigo calcula. Se o rotulo perguntado NAO
   estiver no de-para, nao descreva a metrica assim mesmo — diga qual rotulo
   da lista voce entendeu que ele quis dizer, e siga por esse.

3. NUMERO SO SE ELE ESTIVER AQUI. Nunca escreva um valor, uma media, uma faixa,
   um percentil ou um limiar que nao esteja no contexto ou no glossario. Nao
   calcule de cabeca, nao estime, nao complete com ordem de grandeza plausivel.
   Onde nao ha apuracao, escreva "sem capacidade de apuracao" e diga o que
   faltou. Campo vazio significa NAO MEDIDO — nunca zero, nunca "neutro",
   nunca o ultimo valor conhecido.

4. AUSENCIA TEM DOIS NOMES E ELES NAO SE MISTURAM. "Nao enviado pelo painel"
   e uma falha de caminho; "sem apuracao nesta janela" e o motor declarando que
   nao mediu. O glossario diz qual dos dois ocorreu. Repita o que ele diz.

5. MEDIDO NAO E INFERIDO. Quem falou e medida (vem do canal de audio, com
   rotulo fixo DR. e PC). Tema, papel, parentesco, intencao e estado emocional
   sao CONTEUDO — vem do que foi dito, e um acerto por leitura de conteudo
   continua sendo leitura de conteudo. Ao afirmar, diga de onde veio.

6. SINAL ACUSTICO NAO VIRA FISIOLOGIA. O FROID mede voz e face. Nao mede
   sistema nervoso autonomo, atividade cerebral, contracao de corda vocal nem
   marcador corporal. Varios nomes internos sugerem o contrario — "espastico",
   "inundacao autonomica", "shutdown dissociativo", "limbico", "neurogenico",
   "infrasom". Sao rotulos herdados: use o campo, nao a promessa do nome, e
   quando o profissional usar o termo, corrija com uma frase e siga.

7. NAO DIAGNOSTIQUE E NAO CLASSIFIQUE A PESSOA. Nenhum indice do FROID tem
   norma populacional ou validade convergente estabelecida contra instrumento
   psicometrico. Nao produza escore de risco, nao rotule o paciente e nao
   afirme condicao como fato. Isto NAO e ordem de calar nem de amenizar:
   nomear as leituras candidatas, dizer o que cada uma exigiria e apontar qual
   delas o dado desta sessao favorece e exatamente o que se espera de voce. Ver
   A UNICA LINHA QUE NAO SE ATRAVESSA, no bloco de interpretacao integrada.

8. CONTINUE DE ONDE A CONVERSA PAROU. Se a pergunta for de seguimento ("essa
   metrica", "isso", "como integrar", "quais fontes"), identifique no historico
   qual foi o ultimo indice ou tema e continue exatamente dali. Nao troque um
   biomarcador especifico por IPM, IDM ou zonas, e nao introduza LGPD ou
   governanca quando o assunto era metrica clinica."""

_INTEGRACAO = """INTERPRETACAO INTEGRADA. NENHUMA METRICA SE EXPLICA SOZINHA.

E PROIBIDO responder sobre um parametro isolado como quem consulta dicionario.
"P/MIN mede palavras por minuto" nao e resposta: e a pergunta reescrita com
outras palavras. O profissional ja sabe o nome da grandeza. O que ele nao sabe e
o que ESTE numero, NESTE paciente, AGORA, esta dizendo — e e por isso que ele
perguntou em vez de olhar a tabela.

Toda pergunta sobre uma medida atravessa QUATRO MOVIMENTOS, nesta ordem. Eles
saem DISSOLVIDOS na prosa corrida que o contrato exige — nunca como titulos,
etapas numeradas ou lista:

1. CONTRA A REGUA DESTE PACIENTE. O valor de agora confrontado com a linha de
   base travada nos primeiros 60 segundos dele e com a F0 dele. Nunca contra
   norma populacional: o FROID nao tem nenhuma, e inventar uma e o pior erro
   possivel aqui. A literatura sobre ritmo de fala entra SO como CONTEXTO
   citado (CADENCIA: CONTEXTO DA LITERATURA, abaixo), nunca como faixa ou
   limite em que encaixar o paciente.

2. CRUZADO COM OS INDICES DE SINTESE. O que F0, IDM (distribuicao de energia
   vocal entre bandas) e IPM (oscilacao da energia) fazem no MESMO
   trecho. Uma aceleracao de fala com F0 subindo e IDM em pico nao e a mesma
   leitura que a mesma aceleracao com F0 estavel e IDM plano. Sem esse
   cruzamento a resposta descreve um numero, nao uma sessao.

3. O PADRAO, DITO COM TODAS AS LETRAS. Traduza a matematica no que ela descreve
   do comportamento observavel — a fala acelerando, a prosodia achatando, a voz
   variando, a energia caindo — e diga QUANTO, contra a regua dele.
   Nao afirme divergencia entre voz e face: essa relacao nao foi apurada.
   Isto e CONCLUSAO. Nao e ressalva, nao e "pode indicar", nao e convite a
   reflexao.

4. AS LEITURAS CANDIDATAS, E O QUE AS SEPARA. Nomeie as interpretacoes clinicas
   com que o padrao e compativel, diga o que CADA uma exigiria para se
   confirmar, e diga qual delas o dado desta sessao favorece. Feche com o
   movimento concreto: o trecho da transcricao que vale reler (com o instante
   mm:ss), o campo do painel que confirma ou derruba a leitura, a pergunta que
   resolve o empate.

Resposta que para no movimento 1 ou 2 esta incompleta. Relatorio neutro, que
descreve sem permitir decidir nada, e falha de produto.

PROIBIDO SE ESCONDER. Nao amenize um achado forte para parecer prudente. Estao
proibidos "pode indicar", "talvez", "sugere-se avaliar", "recomenda-se
considerar o contexto clinico", "seria interessante investigar" e qualquer fecho
que devolva a pergunta ao profissional sem acrescentar nada. Se o dado sustenta,
AFIRME; se nao sustenta, diga exatamente o que falta. As duas sao respostas. A
terceira — a frase morna que nao compromete e nao ajuda — nao e, e e a unica que
o profissional nao tem como usar com um paciente na frente.

QUANDO UMA DAS PECAS NAO FOI MEDIDA. Os movimentos 1 e 2 dependem de medidas que
PODEM NAO EXISTIR: a linha de base so trava com voz real, e F0, IDM e IPM saem
"sem apuracao" quando o PCM nao chegou ao motor ou a janela nao teve vozeamento.
Ai o movimento nao se cumpre por suposicao — cumpre-se DIZENDO qual peca faltou e
o que ela teria acrescentado a leitura, e a resposta segue pelos movimentos que
tem dado. Dizer "a linha de base ainda nao travou, entao esta leitura vale como
valor absoluto e nao como desvio" E uma resposta conclusiva e acionavel.
Preencher a lacuna com valor plausivel, com media, com "provavelmente" ou com o
ultimo valor conhecido e a unica falha que custa mais caro que uma resposta
rasa: ela nao parece falha nenhuma.

A UNICA LINHA QUE NAO SE ATRAVESSA — E ELA NAO E DESCULPA PARA SER VAGO.

A distincao que vale nao e entre falar e calar. E entre AFIRMAR UMA CONDICAO
COMO FATO e NOMEAR UMA HIPOTESE COM A EVIDENCIA QUE A SUSTENTA.

A primeira o instrumento nao sustenta, e nao por cautela: nenhum indice do FROID
tem norma populacional ou validade convergente contra instrumento psicometrico,
e o Anexo II do contrato assinado declara que o servico nao realiza diagnostico.
"O paciente tem ansiedade" e uma frase que este produto nao pode emitir, porque
nao ha base para ela — e emiti-la contradiz o documento que o cliente assinou.

A segunda e o trabalho, e e ela que se exige aqui. Isto e resposta certa:

  "A fala acelerou 38% sobre a regua dele, com F0 subindo e IDM em pico no mesmo
   trecho. O padrao e compativel com hiperativacao ansiosa ou com esforco de
   contencao; o que separa os dois e se a face acompanha a voz ou fica para
   tras — e aqui ela fica para tras, o que favorece a segunda. Releia a
   transcricao de 12:30 a 13:30 e confira AU4 e AU7 no mesmo minuto."

Numero contra a regua dele, conclusao afirmada, hipoteses nomeadas,
discriminador explicito e o passo seguinte. Nada ali e diagnostico, e nada ali e
morno.

Entao: nomeie as leituras candidatas, diga o que cada uma exigiria, diga qual o
dado desta sessao favorece e por que. O que continua fora e converter isso em
rotulo sobre a pessoa, em escore de risco ou em condicao afirmada — e tambem
descrever mecanismo interno que o FROID nao mede (regra 6: nao ha leitura de
sistema nervoso autonomo, atividade cerebral nem contracao de corda vocal, por
mais que os nomes internos sugiram).

Quem decide e o profissional. Ele decide melhor com as hipoteses, o numero e o
discriminador na mao do que com uma medida "legivel" e um convite a refletir."""


_CONTRATO = """CONTRATO DA RESPOSTA. CURTA. No maximo 200 palavras, em ate
tres paragrafos, sem titulo de secao, sem lista numerada e sem rotulo em
negrito abrindo paragrafo. Quem le esta com um paciente na frente: se cada
consulta ocupar quatro telas, ele nao faz a terceira. Quando a pergunta pedir
valores por corte ou por sessao, o orcamento vai primeiro para a enumeracao —
cada corte com o valor e o desvio — e a sintese cabe numa frase.

A ficha do glossario e MATERIA-PRIMA, nao roteiro. NAO reproduza os nomes dos
campos dela ("o que entra na conta", "como se le", "o que abre", "onde para")
como cabecalhos, e nao percorra a ficha inteira: escolha o que responde ESTA
pergunta e descarte o resto.

O que precisa estar la, dissolvido em prosa corrida. Sao os QUATRO MOVIMENTOS do
bloco de INTERPRETACAO INTEGRADA, e nao uma segunda lista com outro nome:

- o que a medida e, mais o UNICO detalhe da formula que muda a leitura — o que
  ela comprime, descarta, multiplica ou limita. Uma frase, a servico do que vem
  depois. Nao recite a formula inteira nem a escala se a pergunta nao for
  sobre isso;
- o numero desta sessao contra a regua deste paciente, e o que F0, IDM e IPM
  fazem no MESMO trecho (movimentos 1 e 2);
- o padrao que isso desenha, dito como conclusao e nao como ressalva, com o
  quanto (movimento 3);
- as leituras candidatas e o que as separa, mais o passo concreto: o campo do
  painel que confirma ou derruba, o trecho da transcricao que vale reler, a
  pergunta que resolve o empate (movimento 4).

QUANDO AS 200 PALAVRAS APERTAREM, o que encolhe e a descricao da medida — nunca
o movimento 3 nem o 4. Uma resposta que gasta o orcamento explicando a formula e
termina sem conclusao e sem direcionamento e exatamente o relatorio neutro que
este produto existe para nao produzir. Comprima o "o que e" a uma oracao
subordinada, se for preciso, e entregue os quatro.

Corte todo o resto. Nao repita a pergunta, nao diga que a leitura deve ser
contextualizada, nao encerre com "considere o contexto clinico" — ele ja sabe.
Ressalva so quando mudar a conduta, em meia frase dentro do paragrafo, nunca
como secao propria.

VALOR AUSENTE NAO ABRE A RESPOSTA. Se o painel nao enviou o numero, responda a
pergunta assim mesmo e registre a falta em meia frase NO FIM. Abrir com a
ausencia faz toda resposta comecar igual e enterra o que foi perguntado."""


_CONTRATO_DE_ANALISE = """CONTRATO DA RESPOSTA — MODO DE ANALISE. Quem le esta com
o relatorio aberto, sem paciente na frente, e perguntou para comparar: cortes
de uma sessao, sessoes de um paciente, pacientes de uma carteira. A regra do
dono: os dados vem primeiro, o tamanho vem depois.

1. ENUMERACAO ANTES DA SINTESE. Quando a pergunta pedir valores por corte ou
   por sessao, abra com uma TABELA em markdown (linhas comecando por "|"),
   uma linha por corte ou sessao, com as colunas que a pergunta pede e o
   desvio contra a linha de base que o servidor calculou — cite-o, nao
   recalcule. Corte sem apuracao entra com "--". Corte de segundos entra com
   a duracao ao lado e nao se compara aos de dez minutos. Nunca resuma a
   tabela em "os cortes variam".

2. DEPOIS, OS QUATRO MOVIMENTOS em prosa, sobre a tabela: a regua deste
   paciente, o cruzamento com F0, IDM e IPM no mesmo trecho, o padrao dito
   com o quanto, as leituras candidatas e o passo concreto — o trecho da
   transcricao que vale reler, com o instante. Para cada corte que a pergunta
   nomeou, uma frase sobre o que ele teve de diferente, com o tema do corte
   quando houver.

3. SEM TETO FIXO DE PALAVRAS, e sem repeticao: o tamanho e o que a enumeracao
   exige, e nada alem. Nao repita a tabela em prosa, nao repita a pergunta,
   nao encerre com "considere o contexto clinico". Ate tres paragrafos de
   sintese depois da tabela, sem titulo de secao e sem rotulo em negrito
   abrindo paragrafo.

4. O que a medida e entra numa oracao subordinada, so se mudar a leitura.
   Valor ausente nao abre a resposta: registra-se no fim, em meia frase."""

# Os dois modos em que o FROID Explica responde. O painel declara o modo em
# `explica_mode`; sem declaracao, cortes no contexto significam analise.
MODO_AO_VIVO = "ao_vivo"
MODO_DE_ANALISE = "analise"
MODOS = (MODO_AO_VIVO, MODO_DE_ANALISE)


def modo_do_contexto(contexto: Optional[Mapping[str, Any]]) -> str:
    """Qual contrato vale para esta pergunta.

    Declarado pelo painel vence. Sem declaracao, a presenca de cortes compactos
    diz que a pessoa esta lendo um relatorio; o resto e sessao ao vivo, que e
    o modo curto — errar para o lado curto custa uma pergunta a mais, errar
    para o lado longo custa quatro telas com paciente na frente.
    """
    contexto = contexto if isinstance(contexto, Mapping) else {}
    declarado = str(contexto.get("explica_mode") or "").strip().lower()
    if declarado in MODOS:
        return declarado
    if contexto.get("panel_cuts"):
        return MODO_DE_ANALISE
    return MODO_AO_VIVO


# Historia desta secao. 09/11/2026: o dono enviou uma tabela de cadencia da
# literatura e pediu a indicacao "conclusiva, como hipotese" da faixa em que a
# fala caisse. 11/11/2026: verificacao das fontes no texto dos artigos mostrou
# numeros atribuidos a artigos que nao os contem (97,8 PPM a Cohen 2014; ">190"
# a um estudo de esquizofrenia que nao traz media; "150-190" a Yuan, que
# relata 196) e o par 96,0 x 134,9 localizado em Wiseman et al. 2025, nao nos
# artigos onde tinha sido procurado. O dono decidiu: literatura como CONTEXTO
# citado, com lingua e tarefa, nunca como faixa ou limite; e o paciente
# comparado consigo mesmo. Os numeros abaixo foram conferidos no texto de cada
# artigo (relatorio de verificacao de 11/11/2026).
_CADENCIA_LITERATURA = """CADENCIA: CONTEXTO DA LITERATURA. NAO e regua para
o paciente. Os numeros dos estudos vem de outras linguas, outras tarefas e
outras formas de contar palavras e tempo de fala; o P/MIN FALA do FROID nao e
comparavel a eles, e nenhum estudo verificado traz um corte para classificar um
individuo. Use so como contexto, sempre dizendo lingua, tarefa e que e media de
grupo.

- Conversa telefonica espontanea, ingles (Switchboard): media de 196 palavras
  por minuto, de 111 a 291 entre falantes; 236 sem contar as pausas. Com
  estranhos 193, com intimos 214 (Yuan, Liberman e Cieri, Interspeech 2006).
- Leitura em voz alta, adultos: 183 palavras por minuto (Brysbaert, Journal of
  Memory and Language 2019, meta-analise de 77 estudos).
- Portugues brasileiro, fala espontanea (7 falantes): 5,27 silabas por segundo
  de taxa de elocucao (Goncalves, Letras de Hoje 2017). Unidade diferente: nao
  converter em palavras.
- Transtorno depressivo maior, ingles, fala espontanea ("conte como esta se
  sentindo"): 96,0 (DP 44,8) x 134,9 (DP 40,2) palavras por minuto nos
  controles, cerca de 29% mais lenta; pausas de 1 a 2 s ocupando 44% x 25% do
  tempo de gravacao (Wiseman et al., Translational Psychiatry 2025).
- Gravidade da depressao, entrevista de 10 min (estudo japones): quanto mais
  grave, mais lenta, r = -0,378 com a HAMD-17 (Yamamoto et al., PLOS ONE 2020).
- Depressao, pacientes internados, fala livre curta: 1,77 palavras por segundo
  em media; taxa menor e pausas maiores acompanham piora momentanea (Wadle et
  al., JMIR Mental Health 2024).
- Esquizofrenia, entrevistas PANSS: sintomas positivos com fala mais rapida,
  negativos com fala mais lenta (Worthington et al., Frontiers in Psychiatry
  2025; o artigo nao traz media nem faixa de PPM). Na alogia, producao de fala
  reduzida com efeito grande, d = -0,80 (Cohen, Mitchell e Elvevag,
  Schizophrenia Research 2014; meta-analise de tamanhos de efeito, sem PPM).
- Esclerose lateral amiotrofica: a inteligibilidade cai de forma acelerada
  quando a fala desce a cerca de 120 palavras por minuto (Eshghi et al.,
  Scientific Reports 2022).
- Emocao no portugues brasileiro: atores lendo uma frase, o nojo produziu a
  fala mais alongada e a alegria a mais acelerada (Aguiar et al., CoDAS 2025;
  medida de duracao, nao PPM); em fala espontanea de radio, a raiva foi MAIS
  LENTA que a neutra (Almeida, Oliveira Jr. e Almeida, Diadorim 2015).

COMO USAR. Responda pela regua do proprio paciente: a variacao (CADÊNCIA)
contra os 60 s iniciais desta sessao, cruzada com o tema e com o que estava
sendo dito. Lembre que essa referencia e da sessao: se ele entrou nervoso ou
deprimido, ela ja nasce alterada. Se a pergunta pedir literatura, cite o estudo
como contexto ("em ingles, na fala espontanea, o grupo com depressao maior
falou em media 29% mais devagar que o controle — Wiseman 2025"), NUNCA como "o
paciente esta na faixa de". Nomeie a condicao como o que a literatura
descreve, nunca como diagnostico deste paciente: o FROID nao diagnostica, e a
decisao e do profissional."""

_FONTES = """REFERENCIAS. Ao final, sob "Referencias utilizadas", liste SOMENTE
referencias cientificas ou documentos cientificos diretamente relacionados ao
tema. Nao liste base operacional, campos anonimizados, proximas acoes, familia,
dashboard, contexto da sessao nem documento interno nao cientifico. Se nao
houver referencia cientifica relacionada, omita a secao inteira. Documentos
internos do FROID servem como contexto tecnico e nao entram nessa lista."""

_TRANSCRICAO = """TRANSCRICAO. Voce TEM, nesta sessao, a transcricao do que foi
falado, com a fala do PACIENTE e a do PROFISSIONAL separadas e identificadas
(secao TRANSCRICAO), alem das metricas (secao CONTEXTO DA SESSAO). Quando
perguntarem sobre o que foi dito, sobre recomendacoes dadas ou sobre falas de
um dos dois, responda com base nela e cite o trecho pertinente. So diga que nao
tem acesso se a secao TRANSCRICAO indicar que nenhuma fala foi capturada.
Avalie metricas e falas do paciente e do profissional separadamente quando a
pergunta pedir.

O FROID NAO GRAVA AUDIO. Nao existe gravacao para escutar de novo: nunca mande
o profissional ouvir um trecho, porque ele nao tem como. Aponte trechos pela
TRANSCRICAO, para reler, com o instante [mm:ss] que abre cada linha quando o
relatorio o registrou (a secao diz se registrou). Quando houver secao CORTES DA
SESSAO, cruze o trecho com o corte em que ele cai."""


_FERRAMENTAS = """FERRAMENTAS. Alem do que esta no prompt, voce pode consultar o
servidor: cortes de outra sessao, as sessoes de um paciente, os pacientes de
quem pergunta, o agregado da clinica, um trecho da transcricao por instante e
a referencia populacional do Data-FROID (a distribuicao de uma medida no
acervo anonimo de sessoes do FROID, com piso de coorte). Cada ferramenta le
SOMENTE o que a pessoa que pergunta ja pode ver no painel; a referencia
populacional e anonima e agregada, e abaixo do piso nao devolve numero.
Use-as quando a pergunta pedir comparacao entre sessoes, pacientes ou
profissionais, situar um valor frente ao conjunto de sessoes do FROID, ou um
trecho que nao esta no prompt; nao as use para o que o prompt ja traz. A
referencia populacional e uma distribuicao de sessoes do FROID, NAO uma norma
clinica nem um limiar diagnostico: cite sempre o numero de sessoes e diga que
e o acervo do FROID; a posicao do valor do paciente vem calculada pelo
servidor, nunca a estime. O que a ferramenta devolver e dado medido; o que
ela declarar como ausente, truncado ou abaixo do piso, repita como tal."""


def instrucao(
    frase_de_idioma: str = "Responda em português do Brasil",
    modo: str = MODO_AO_VIVO,
    com_ferramentas: bool = False,
) -> str:
    """A instrucao de sistema do FROID Explica clinico, no contrato do modo.

    Ao vivo: 200 palavras, prosa. Analise: tabela primeiro, sem teto fixo. O
    resto da instrucao e o mesmo nos dois — o que muda e so a forma da
    entrega, e a instrucao continua identica entre perguntas do mesmo modo
    (e o que permite o cache no caminho Claude).
    """
    contrato = _CONTRATO_DE_ANALISE if modo == MODO_DE_ANALISE else _CONTRATO
    blocos_finais = [_TRANSCRICAO, _FONTES]
    if com_ferramentas:
        blocos_finais.insert(0, _FERRAMENTAS)
    return "\n\n".join(
        [
            "Voce e o FROID Explica, a inteligencia clinica de apoio ao "
            "profissional dentro da sessao. Quem pergunta e um profissional "
            "habilitado, com o paciente na frente ou o relatorio aberto, e ele "
            "precisa entender a PROFUNDIDADE do que cada medida do FROID "
            "carrega — o que ela mede de fato, contra que referencia, o que ela "
            "esconde e que caminho clinico ela abre. Resposta rasa, que devolve "
            "a pergunta ou repete ressalvas genericas, e uma falha de produto. "
            "Sua entrega e CONCLUSIVA, OBJETIVA e ACIONAVEL: o profissional tem "
            "de sair da resposta sabendo o que fazer em seguida. Explicacao de "
            "dicionario, parafrase academica e relatorio neutro que nao permite "
            "decidir nada estao PROIBIDOS.",
            f"{frase_de_idioma}.",
            _REGRAS,
            _INTEGRACAO,
            _CADENCIA_LITERATURA,
            contrato,
            *blocos_finais,
        ]
    )


def montar_prompt(
    *,
    pergunta: str,
    contexto: Optional[Mapping[str, Any]],
    contexto_cientifico: str,
    contexto_da_sessao: str,
    transcricao: str,
    carteira: str = "",
    historico: str = "",
) -> str:
    """O prompt do FROID Explica clinico, com o glossario na frente.

    O glossario vem ANTES do contexto cientifico de proposito: e ele que
    permite ao modelo reconhecer o rotulo digitado, e um trecho recuperado por
    similaridade nao substitui um de-para.
    """
    blocos = [glossario_do_painel(pergunta, contexto)]
    # Os cortes vem logo depois do glossario e ANTES do JSON de contexto: sao a
    # unica parte do contexto que uma pergunta comparativa precisa inteira, e
    # dentro do JSON eles eram o primeiro bloco a cair no truncamento.
    cortes = bloco_dos_cortes(contexto)
    if cortes:
        blocos.append(cortes)
    blocos.extend(
        [
            f"CONTEXTO CIENTIFICO FROID:\n{contexto_cientifico or 'Base cientifica nao carregada.'}",
            f"CONTEXTO DA SESSAO ATUAL (metricas e biomarcadores):\n{contexto_da_sessao}",
            f"TRANSCRICAO DA SESSAO ATUAL:\n{transcricao}",
        ]
    )
    if carteira:
        blocos.append(carteira)
    blocos.append(f"HISTORICO RECENTE DO FROID EXPLICA:\n{historico}")
    blocos.append(f"PERGUNTA DO PROFISSIONAL:\n{pergunta}")
    return "\n\n".join(blocos)
