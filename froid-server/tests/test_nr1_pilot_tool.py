from pathlib import Path
import re
import sys
import unittest


SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

TOOL = SERVER_DIR / "tools" / "nr1_pilot_dryrun.py"
SOURCE = TOOL.read_text(encoding="utf-8")

# Tudo que guarda dado de pessoa real. O piloto escreve num banco de producao:
# encostar em qualquer uma destas seria inaceitavel.
CLINICAL_TABLES = {
    "patients",
    "patient_assignments",
    "session_reports",
    "consents",
    "credit_ledger",
    "organization_wallets",
    "subscription_plans",
    "organization_subscriptions",
    "automatic_recharges",
    "stripe_webhook_events",
    "data_subject_requests",
    "data_subject_request_events",
    "legal_acceptance_events",
    "audit_events",
    "membership_invitations",
}

# Fora do NR-1, o piloto so pode criar o proprio usuario e vinculo — sem eles a
# agregacao nao roda, porque froid_nr1_dimension_scores exige vinculo ativo.
ALLOWED_NON_NR1 = {"organizations", "users", "organization_memberships", "membership_roles"}


def written_tables():
    return set(
        re.findall(r"(?:INSERT INTO|DELETE FROM|UPDATE)\s+([a-z_]+)", SOURCE)
    ) | set(re.findall(r'\("([a-z_]+)", "organization_id=%s"\)', SOURCE))


class PilotSafetyTests(unittest.TestCase):
    def test_never_writes_to_a_clinical_table(self):
        invadidas = written_tables() & CLINICAL_TABLES
        self.assertEqual(
            invadidas, set(),
            f"O piloto escreve em tabela com dado de pessoa real: {sorted(invadidas)}",
        )

    def test_only_touches_nr1_tables_plus_the_declared_exceptions(self):
        fora = {
            table
            for table in written_tables()
            if table not in ALLOWED_NON_NR1
            and not table.startswith(("assessment_", "aep_", "psychosocial_", "gro_", "measure_", "nr1_", "organization_unit", "worker_"))
        }
        self.assertEqual(fora, set(), f"tabelas inesperadas: {sorted(fora)}")

    def test_everything_it_creates_is_removed(self):
        criadas = set(re.findall(r"INSERT INTO\s+([a-z_]+)", SOURCE))
        destroy = SOURCE[SOURCE.index("def destroy("):SOURCE.index("def main(")]
        removidas = set(re.findall(r"(?:DELETE FROM)\s+([a-z_]+)", destroy)) | set(
            re.findall(r'\("([a-z_]+)", "organization_id=%s"\)', SOURCE)
        )
        # assessment_response_items sai pelo subselect de responses.
        removidas.add("assessment_response_items")
        faltando = criadas - removidas
        self.assertEqual(
            faltando, set(),
            f"O piloto cria mas nao remove: {sorted(faltando)}",
        )

    def test_removal_is_scoped_to_the_pilot(self):
        destroy = SOURCE[SOURCE.index("def destroy("):SOURCE.index("def main(")]
        for statement in re.findall(r"DELETE FROM [a-z_]+[^\"']*", destroy):
            self.assertIn(
                "WHERE", statement,
                f"DELETE sem WHERE apagaria a tabela inteira: {statement}",
            )

    def test_pilot_email_cannot_belong_to_a_real_person(self):
        # .invalid e reservado por RFC 2606 e nunca resolve.
        self.assertIn("@teste.invalid", SOURCE)

    def test_schema_is_ensured_for_every_mode_including_destroy(self):
        """A limpeza também depende de migration.

        A 017 corrige o gatilho que impedia remover os critérios do GRO. Como
        o schema só era aplicado em --create e --report, o --destroy continuava
        batendo no gatilho antigo mesmo com o conserto publicado: a correção
        existia e não chegava a quem precisava dela.
        """
        main = SOURCE[SOURCE.index("def main("):]
        chamada = main.index("ensure_migrations()")
        conexao = main.index("with connect()")
        self.assertLess(
            chamada, conexao,
            "ensure_migrations deve rodar antes de abrir a transação do piloto",
        )
        # A trava era por texto — proibia a frase "if args.create or
        # args.report:" em qualquer lugar do arquivo. Guardava o certo pelo
        # motivo errado: qualquer código novo que use essa condição para outra
        # coisa reprova, e foi o que aconteceu quando `--grant` passou a decidir
        # se o relatório sai. A invariante real é a chamada estar no corpo de
        # main() e não dentro de um `if` — verificável pela indentação.
        linhas = [
            linha for linha in main.splitlines()
            if linha.strip() == "ensure_migrations()"
        ]
        self.assertEqual(len(linhas), 1, "ensure_migrations deve ser chamada uma vez")
        recuo = len(linhas[0]) - len(linhas[0].lstrip())
        self.assertEqual(
            recuo, 4,
            "ensure_migrations não pode ser condicionada ao modo: recuo maior "
            "que 4 significa que ela está dentro de um if",
        )

    def test_uses_a_fixed_namespace_so_removal_is_exact(self):
        self.assertIn("PILOT_NAMESPACE", SOURCE)
        self.assertIn("uuid.uuid5(PILOT_NAMESPACE", SOURCE)

    def test_simulated_answers_are_deterministic(self):
        # Duas execucoes precisam dar o mesmo numero, senao nao ha conferencia.
        self.assertIn("random.Random(", SOURCE)
        self.assertNotIn("random.seed()", SOURCE)

    def test_reexecucao_recalcula_respostas_da_amostra_ampliada(self):
        # A logística era gerada depois de 64 pessoas e agora vem depois de 240.
        # Preservar os itens antigos faria o mesmo piloto divergir entre uma
        # instalação nova e o servidor atualizado.
        simulacao = SOURCE[SOURCE.index("def _simulate_wave("):SOURCE.index("def _scores(")]
        self.assertIn("ON CONFLICT (response_id, item_id) DO UPDATE SET", simulacao)
        self.assertIn("value=EXCLUDED.value", simulacao)


class PilotScenarioTests(unittest.TestCase):
    """O cenario simulado precisa exercitar os tres vereditos de eficacia."""

    def setUp(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("nr1_pilot_dryrun", TOOL)
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)

    def _mean(self, code, polarity, unit, wave, draws=400):
        import random

        rng = random.Random(f"{code}|{wave}")
        dimension = {"code": code, "polarity": polarity}
        valores = [
            self.tool.answer_for(rng, dimension, unit, wave) for _ in range(draws)
        ]
        return sum(valores) / len(valores)

    def test_overload_improves_between_waves(self):
        antes = self._mean("sobrecarga", "risk", self.tool.UNIT_ATENDIMENTO, "baseline")
        depois = self._mean("sobrecarga", "risk", self.tool.UNIT_ATENDIMENTO, "followup")
        self.assertGreater(
            antes - depois, 0.8,
            "o cenario precisa produzir uma melhora clara em sobrecarga",
        )

    def test_harassment_worsens_between_waves(self):
        antes = self._mean("assedio", "risk", self.tool.UNIT_DIGITAL, "baseline")
        depois = self._mean("assedio", "risk", self.tool.UNIT_DIGITAL, "followup")
        self.assertGreater(
            depois - antes, 0.8,
            "o cenario precisa produzir uma piora clara em assedio",
        )

    def test_other_dimensions_stay_inside_the_noise(self):
        antes = self._mean("relacoes", "risk", self.tool.UNIT_LOGISTICA, "baseline")
        depois = self._mean("relacoes", "risk", self.tool.UNIT_LOGISTICA, "followup")
        self.assertLess(
            abs(antes - depois), 0.3,
            "as demais dimensoes devem oscilar dentro do ruido, para que o "
            "veredito 'sem mudanca' seja exercitado",
        )

    def test_answers_stay_inside_the_scale(self):
        import random

        rng = random.Random("escala")
        for code, polarity in (("sobrecarga", "risk"), ("suporte_social", "protective")):
            for wave in ("baseline", "followup"):
                for _ in range(300):
                    valor = self.tool.answer_for(
                        rng, {"code": code, "polarity": polarity},
                        self.tool.UNIT_ATENDIMENTO, wave,
                    )
                    self.assertTrue(1 <= valor <= 5, f"{code} gerou {valor}")

    def test_casos_estrategicos_produzem_os_vereditos_apresentados(self):
        import random
        import statistics

        dimensions = (
            ("mudanca_organizacional", "risk"),
            ("clareza_papel", "protective"),
            ("reconhecimento", "protective"),
            ("suporte_social", "protective"),
            ("autonomia", "protective"),
            ("justica_organizacional", "protective"),
            ("sobrecarga", "risk"),
            ("subcarga", "risk"),
            ("assedio", "risk"),
            ("violencia", "risk"),
            ("relacoes", "risk"),
            ("isolamento", "risk"),
            ("comunicacao", "risk"),
        )
        targets = {
            (self.tool.UNIT_ATENDIMENTO, "sobrecarga"),
            (self.tool.UNIT_ATENDIMENTO, "violencia"),
            (self.tool.UNIT_LOGISTICA, "comunicacao"),
            (self.tool.UNIT_LOGISTICA, "sobrecarga"),
            (self.tool.UNIT_DIGITAL, "assedio"),
            (self.tool.UNIT_DIGITAL, "autonomia"),
        }

        def scores(campaign, wave):
            rng = random.Random(f"{campaign}|{wave}")
            result = []
            for unit_id, total in self.tool.POPULATION.items():
                collected = {code: [] for code, _ in dimensions}
                for _ in range(total):
                    for code, polarity in dimensions:
                        values = [
                            self.tool.answer_for(
                                rng, {"code": code, "polarity": polarity}, unit_id, wave
                            )
                            for _ in range(3)
                        ]
                        collected[code].append(sum(values) / len(values))
                for code, polarity in dimensions:
                    if (unit_id, code) not in targets:
                        continue
                    values = collected[code]
                    critical = 2.0 if polarity == "protective" else (3.0 if code in {"assedio", "violencia"} else 4.0)
                    favorable = 4.0 if polarity == "protective" else (1.5 if code in {"assedio", "violencia"} else 2.0)
                    factor = {
                        "autonomia": "work_organization",
                        "sobrecarga": "workload_demand",
                        "assedio": "harassment_violence",
                        "violencia": "harassment_violence",
                        "comunicacao": "environment_modality",
                    }[code]
                    result.append(self.tool.nr1_compliance.DimensionScore(
                        unit_id=unit_id, dimension_id=code, nr1_factor=factor,
                        polarity=polarity, cut_favorable=favorable,
                        cut_critical=critical, cohort_size=total,
                        mean_score=sum(values) / total,
                        critical_ratio=sum(
                            value <= critical if polarity == "protective" else value >= critical
                            for value in values
                        ) / total,
                        score_stddev=statistics.stdev(values),
                        consequences=("transtorno_mental",), measure_efficacy="none",
                        exposed_workers=total,
                    ))
            return result

        verdicts = {
            (item.unit_id, item.dimension_id): item
            for item in self.tool.nr1_effectiveness.compare_campaigns(
                scores(self.tool.CAMPAIGN_BASE, "baseline"),
                scores(self.tool.CAMPAIGN_FOLLOW, "followup"),
            )
        }
        self.assertEqual(verdicts[(self.tool.UNIT_ATENDIMENTO, "sobrecarga")].verdict, "effective")
        self.assertEqual(verdicts[(self.tool.UNIT_ATENDIMENTO, "violencia")].verdict, "effective")
        self.assertEqual(verdicts[(self.tool.UNIT_LOGISTICA, "comunicacao")].verdict, "effective")
        self.assertEqual(verdicts[(self.tool.UNIT_LOGISTICA, "sobrecarga")].verdict, "partial")
        self.assertEqual(verdicts[(self.tool.UNIT_DIGITAL, "autonomia")].verdict, "effective")
        assedio = verdicts[(self.tool.UNIT_DIGITAL, "assedio")]
        self.assertEqual(assedio.verdict, "worsened")
        self.assertTrue(assedio.requires_correction)

    def test_pseudonyms_are_unique_across_the_whole_population(self):
        """O banco impõe um pseudônimo por pessoa por campanha.

        A primeira versão do roteiro numerava a partir de zero em cada unidade
        e colidia na segunda — simulava duas pessoas com o mesmo crachá. A
        restrição do banco estava certa; o gerador é que estava errado.
        """
        gerados = [
            self.tool.pseudonym_for(unit_id, indice)
            for unit_id, total in self.tool.POPULATION.items()
            for indice in range(total)
        ]
        self.assertEqual(
            len(gerados), len(set(gerados)),
            "pseudônimos colidem entre unidades da mesma campanha",
        )

    def test_pseudonym_is_deterministic(self):
        unit = self.tool.UNIT_ATENDIMENTO
        self.assertEqual(
            self.tool.pseudonym_for(unit, 7), self.tool.pseudonym_for(unit, 7)
        )

    def test_ids_are_unique_across_units(self):
        """Convite e resposta também derivam de (campanha, unidade, índice)."""
        import uuid as uuid_module

        vistos = set()
        for campaign in (self.tool.CAMPAIGN_BASE, self.tool.CAMPAIGN_FOLLOW):
            for unit_id, total in self.tool.POPULATION.items():
                for indice in range(total):
                    for prefixo in ("invite", "response"):
                        gerado = uuid_module.uuid5(
                            self.tool.PILOT_NAMESPACE,
                            f"{prefixo}/{campaign}/{unit_id}/{indice}",
                        )
                        self.assertNotIn(gerado, vistos, f"{prefixo} duplicado")
                        vistos.add(gerado)

    def test_population_crosses_both_cohort_floors(self):
        from nr1_compliance import MIN_COHORT_CUT, MIN_COHORT_TOTAL

        total = sum(self.tool.POPULATION.values())
        self.assertGreaterEqual(total, MIN_COHORT_TOTAL)
        for unit, count in self.tool.POPULATION.items():
            self.assertGreaterEqual(count, MIN_COHORT_CUT, f"{unit} abaixo do piso")


if __name__ == "__main__":
    unittest.main()


class ORenomearNaoDeixaPilotoOrfao(unittest.TestCase):
    """Renomear a organizacao do piloto sem cuidar da remocao a deixa no banco.

    `destroy` confere o nome antes de apagar — e a trava e certa: e o que
    impede o script de remover uma organizacao real que por acaso tivesse o
    mesmo id. Mas trocar a constante sozinha faria o --destroy nao encontrar a
    organizacao criada com o nome anterior, e ela ficaria para sempre no banco,
    com nome de demonstracao, aparecendo na lista de alguem.

    Apurado em 27/08/2026, ao renomear para "FROID NR-1 Piloto 01".
    """

    def setUp(self):
        self.fonte = SOURCE

    def test_a_remocao_aceita_os_nomes_anteriores(self):
        self.assertIn("NOMES_ANTERIORES", self.fonte)
        self.assertIn("legal_name = ANY(%s)", self.fonte)

    def test_a_criacao_renomeia_organizacao_ja_existente(self):
        # Sem isto a primeira execucao fixa o nome e as seguintes so parecem
        # funcionar: o ON CONFLICT antigo so atualizava organization_type.
        self.assertIn("legal_name=EXCLUDED.legal_name", self.fonte)
        self.assertIn("display_name=EXCLUDED.display_name", self.fonte)

    def test_o_nome_atual_nao_esta_vazio(self):
        self.assertIn(
            'ORG_LEGAL_NAME = "FROID NR-1 Piloto 01 — DADOS SIMULADOS"',
            self.fonte,
        )


class DocumentoCompletoDoPiloto(unittest.TestCase):
    """O aviso global identifica o piloto; os documentos descrevem o caso."""

    def setUp(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("nr1_pilot_documentos", TOOL)
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)

    def test_aviso_global_substitui_rotulos_repetidos_nos_campos(self):
        proibidos = (
            "demonstração", "dados simulados", "fictício", "fictícia",
            "simulado", "simulada", "cenográfico", "cenográfica",
            "hipótese do piloto", "premissa demonstrativa", "papel simulado",
            "decisão demonstrativa", "exercício demonstrativo",
        )
        self.assertIn("DADOS SIMULADOS", self.tool.ORG_DISPLAY_NAME)
        etapa = (
            SERVER_DIR.parent / "froid-dashboard" / "src" / "components" /
            "nr1" / "EtapaNr1.tsx"
        ).read_text(encoding="utf-8")
        self.assertIn("Demonstração · dados simulados · sem validade documental", etapa)
        for unidade in self.tool.POPULATION:
            for onda in ("baseline", "followup"):
                campos = self.tool._aep_text(unidade, onda)
                textos = []
                for nome, valor in campos.items():
                    if isinstance(valor, bool):
                        continue
                    self.assertTrue(valor.strip(), f"campo AEP vazio: {nome}")
                    self.assertFalse(
                        any(marcador in valor.lower() for marcador in proibidos),
                        f"campo AEP repete o aviso global: {nome}",
                    )
                    textos.append(valor)
                self.assertEqual(
                    len(textos), len(set(textos)),
                    f"a AEP de {unidade}/{onda} repete conteúdo entre campos",
                )

    def test_evidencias_contam_ocorrencias_diferentes(self):
        textos = []
        for unidade in self.tool.POPULATION:
            for onda in ("baseline", "followup"):
                evidence = self.tool._evidence_summaries(unidade, onda)
                self.assertEqual(
                    set(evidence),
                    {
                        "questionnaire", "activity_observation", "worker_dialogue",
                        "document_analysis", "workshop", "cipa_manifestation",
                    },
                )
                textos.extend(evidence.values())
        self.assertEqual(len(textos), len(set(textos)))
        self.assertTrue(any("recusa técnica" in texto for texto in textos))
        self.assertTrue(any("WMS" in texto for texto in textos))
        self.assertTrue(any("ranking nominal" in texto for texto in textos))

    def test_rede_farmaceutica_tem_cinco_grupos_e_escala_nacional(self):
        # Três setores originais e, desde 26/11/2026, a gerência e a
        # subgerência das lojas lidas por função (Leitura de Governança).
        self.assertEqual(len(self.tool.POPULATION), 5)
        self.assertEqual(sum(self.tool.POPULATION.values()), 530)
        loja = self.tool._aep_text(self.tool.UNIT_ATENDIMENTO, "baseline")
        self.assertIn("1.084 farmácias", loja["real_work_description"])
        self.assertIn("sete estados", loja["real_work_description"])

    def test_planos_sao_especificos_por_setor_e_fator(self):
        fatores = (
            "work_organization", "workload_demand",
            "harassment_violence", "environment_modality",
        )
        medidas = []
        for unidade in self.tool.POPULATION:
            for fator in fatores:
                conteudo = self.tool._action_plan_text(
                    {
                        "unit_id": unidade,
                        "nr1_factor": fator,
                        "plan_action": "introduce",
                        "priority_rank": 1,
                        "risk_level": "critical",
                    },
                    "Condição avaliada",
                    implemented=False,
                )
                self.assertIn("Entrega prevista:", conteudo["evidence"])
                self.assertNotIn("simulad", conteudo["measure"].lower())
                self.assertNotIn("demonstra", conteudo["measure"].lower())
                medidas.append(conteudo["measure"])
        self.assertEqual(len(medidas), len(set(medidas)))

    def test_ciclo_liga_as_duas_campanhas_a_documentos(self):
        fonte = SOURCE[SOURCE.index("def complete_cycle("):SOURCE.index("def _json(")]
        self.assertIn("_create_aep_documents", fonte)
        self.assertIn("_store_inventory", fonte)
        self.assertIn("_store_action_plan", fonte)
        self.assertIn("_store_effectiveness", fonte)
        self.assertIn("CAMPAIGN_BASE", fonte)
        self.assertIn("CAMPAIGN_FOLLOW", fonte)

    def test_inventario_recebe_o_vinculo_com_a_aep(self):
        fonte = SOURCE[SOURCE.index("def _store_inventory("):SOURCE.index("def _create_aep_documents(")]
        self.assertIn("criteria_id, aep_id", fonte)
        self.assertIn("aep_by_unit[risk.unit_id]", fonte)

    def test_reavaliacao_abre_correcao_sem_inventar_terceira_medicao(self):
        fonte = SOURCE[SOURCE.index("def complete_cycle("):SOURCE.index("def _json(")]
        self.assertIn("implemented=False", fonte)
        self.assertNotIn("CAMPAIGN_FOLLOW, follow_graded, implemented=True", fonte)

    def test_reexecucao_remove_somente_planos_antigos_do_piloto(self):
        fonte = SOURCE[SOURCE.index("def complete_cycle("):SOURCE.index("def _json(")]
        self.assertIn(
            "DELETE FROM psychosocial_action_plan WHERE organization_id=%s",
            fonte,
        )
        self.assertIn(
            "DELETE FROM measure_effectiveness_reviews WHERE organization_id=%s",
            fonte,
        )
        self.assertIn("(ORG_ID,)", fonte)

    def test_eficacia_atualiza_apenas_a_medida_deterministica(self):
        fonte = SOURCE[
            SOURCE.index("def _store_effectiveness("):
            SOURCE.index("def _store_action_plan(")
        ]
        self.assertIn('f"action/{CAMPAIGN_BASE}/', fonte)
        self.assertIn("WHERE plan.id=%s AND plan.organization_id=%s", fonte)
        self.assertNotIn("ORDER BY plan.created_at LIMIT 1", fonte)

    def test_sql_dos_documentos_recebe_todos_os_parametros(self):
        """Falha antes do servidor se qualquer INSERT tiver marcador sem valor."""
        class Connection:
            def execute(self, query, params=()):
                self.assertEqual(query.count("%s"), len(params), query)
                return self

            def assertEqual(self, left, right, query):
                if left != right:
                    raise AssertionError(
                        f"SQL tem {left} marcadores e recebeu {right} valores: {query}"
                    )

        risk = self.tool.nr1_compliance.GradedRisk(
            dimension_id="00000000-0000-4000-8000-000000000001",
            nr1_factor="work_organization",
            unit_id=self.tool.UNIT_ATENDIMENTO,
            cohort_size=64,
            mean_score=3.2,
            critical_ratio=0.4,
            exposure_level=4,
            severity=4,
            probability=4,
            risk_level="critical",
            consequence="transtorno_mental",
            consequences_considered=("transtorno_mental",),
            measure_efficacy="none",
            exposed_workers=64,
            criteria_version=1,
            rationale="dado calculado de teste",
        )
        verdict = self.tool.nr1_effectiveness.EffectivenessVerdict(
            unit_id=self.tool.UNIT_ATENDIMENTO,
            dimension_id=risk.dimension_id,
            baseline_cohort=64,
            followup_cohort=64,
            baseline_mean=4.0,
            followup_mean=3.0,
            baseline_position=0.8,
            followup_position=0.5,
            effect_size=0.9,
            effect_margin=0.3,
            significant=True,
            verdict="effective",
            measure_efficacy="effective",
            requires_correction=False,
            triggers_review=False,
            rationale="comparação de teste",
        )
        connection = Connection()
        self.tool._create_aep_documents(connection, self.tool.CAMPAIGN_BASE, "baseline")
        self.tool._store_inventory(
            connection,
            self.tool.CAMPAIGN_BASE,
            [risk],
            {self.tool.UNIT_ATENDIMENTO: self.tool.pilot_id("aep/test")},
        )
        self.tool._store_action_plan(
            connection, self.tool.CAMPAIGN_BASE, [risk], implemented=True
        )
        self.tool._store_effectiveness(connection, [verdict])

    def test_varias_contas_recebem_acesso_na_mesma_transacao(self):
        main = SOURCE[SOURCE.index("def main("):]
        self.assertIn('action="append"', main)
        self.assertLess(
            main.index("validate_grant_accounts(connection"),
            main.index("create(connection)"),
        )
        self.assertIn("for email in args.grant or []", main)
        self.assertIn("grant_access(connection, email)", main)

    def test_contas_ausentes_sao_validadas_em_lote(self):
        fonte = SOURCE[
            SOURCE.index("def validate_grant_accounts("):
            SOURCE.index("def main(")
        ]
        self.assertIn("lower(email) = ANY(%s)", fonte)
        self.assertIn("dado do piloto foi criado", fonte)


class CriteriosPublicadosSaoOsUsados(unittest.TestCase):
    """O piloto classifica pelos mesmos critérios que publica.

    Até 23/11/2026 o piloto publicava os critérios como versão 1 e classificava
    com o DEFAULT_CRITERIA (versão 0): cada risco do inventário dizia "v0"
    abaixo do documento que dizia "versão 1". O teste enumera TODAS as chamadas
    de `grade_all` do roteiro (regra 2.8): uma chamada nova sem o critério
    publicado quebra aqui.
    """

    def test_toda_gradacao_usa_os_criterios_publicados(self):
        import ast

        chamadas = [
            no for no in ast.walk(ast.parse(SOURCE))
            if isinstance(no, ast.Call)
            and isinstance(no.func, ast.Attribute)
            and no.func.attr == "grade_all"
        ]
        self.assertGreaterEqual(len(chamadas), 3)
        for chamada in chamadas:
            argumentos = [ast.unparse(a) for a in chamada.args[1:]]
            argumentos += [ast.unparse(k.value) for k in chamada.keywords]
            self.assertIn("PILOT_CRITERIA", argumentos, ast.unparse(chamada))

    def test_documento_publicado_e_o_criterio_usado_tem_a_mesma_versao(self):
        sys.path.insert(0, str(SERVER_DIR / "tools"))
        import nr1_pilot_dryrun

        self.assertEqual(nr1_pilot_dryrun.PILOT_CRITERIA.version, 1)
        self.assertIn("PILOT_CRITERIA.as_document()", SOURCE)
        # A única leitura do padrão é a que monta PILOT_CRITERIA.
        self.assertEqual(SOURCE.count("DEFAULT_CRITERIA.as_document()"), 1)


class LeituraDeGovernancaNoPiloto(unittest.TestCase):
    """A liderança das lojas lida por função, e cada linha com o seu endereço.

    26/11/2026. O piloto avaliava três grupos de exposição sem endereço nenhum:
    todas as linhas do inventário saíam sem dizer onde está o risco, que é o
    que o PGR por estabelecimento (NR-1 1.5.3.1.1.1) exige. Agora há 45
    estabelecimentos, a cobertura de cada grupo e duas funções novas.
    """

    def setUp(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("nr1_pilot_governanca", TOOL)
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)

    def test_os_grupos_originais_vem_primeiro_e_mantem_as_respostas(self):
        # Um único gerador por campanha percorre as unidades em ordem. Grupo
        # novo antes dos antigos mudaria todas as respostas já publicadas.
        self.assertEqual(
            list(self.tool.POPULATION)[:3],
            [self.tool.UNIT_ATENDIMENTO, self.tool.UNIT_LOGISTICA, self.tool.UNIT_DIGITAL],
        )

    def test_estrutura_de_quarenta_lojas_quatro_centros_e_a_central(self):
        self.assertEqual(len(self.tool.LOJAS), 40)
        self.assertEqual(len(self.tool.CENTROS_DE_DISTRIBUICAO), 4)
        self.assertEqual(len(self.tool.ESTABELECIMENTOS), 45)
        ids = [site[0] for site in self.tool.ESTABELECIMENTOS]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertFalse(set(ids) & set(self.tool.POPULATION))
        nomes = [site[1] for site in self.tool.ESTABELECIMENTOS]
        self.assertEqual(len(nomes), len(set(nomes)))

    def test_toda_pessoa_de_cada_grupo_tem_endereco(self):
        self.assertEqual(set(self.tool.COBERTURA), set(self.tool.POPULATION))
        for unidade, total in self.tool.POPULATION.items():
            cobertura = self.tool.COBERTURA[unidade]
            self.assertTrue(cobertura, f"{unidade} sem estabelecimento")
            self.assertEqual(sum(pessoas for _, pessoas in cobertura), total)
            enderecos = [site for site, _ in cobertura]
            self.assertEqual(len(enderecos), len(set(enderecos)))

    def test_cada_loja_tem_gerente_subgerente_e_equipe(self):
        for site_id, nome, _ in self.tool.LOJAS:
            for unidade in (
                self.tool.UNIT_GERENTES, self.tool.UNIT_SUBGERENTES,
                self.tool.UNIT_ATENDIMENTO,
            ):
                self.assertIn(
                    site_id, {site for site, _ in self.tool.COBERTURA[unidade]},
                    f"{nome} sem {self.tool.UNIT_NAMES[unidade]}",
                )
            self.assertEqual(self.tool.efetivo_do_estabelecimento(site_id), 8)

    def test_nenhum_estabelecimento_fica_vazio(self):
        for site_id, nome, _ in self.tool.ESTABELECIMENTOS:
            self.assertGreater(self.tool.efetivo_do_estabelecimento(site_id), 0, nome)

    def test_a_loja_nao_publica_sozinha_e_a_funcao_sim(self):
        """É o motivo da leitura por função."""
        from nr1_compliance import MIN_COHORT_CUT

        self.assertLess(
            self.tool.efetivo_do_estabelecimento(self.tool.LOJAS[0][0]), MIN_COHORT_CUT
        )
        for unidade in (self.tool.UNIT_GERENTES, self.tool.UNIT_SUBGERENTES):
            self.assertGreaterEqual(self.tool.POPULATION[unidade], 40)

    def test_criacao_grava_enderecos_e_cobertura(self):
        criar = SOURCE[SOURCE.index("def create("):SOURCE.index("def _aep_text(")]
        self.assertIn("VALUES (%s,%s,'site',%s,%s,%s,'active')", criar)
        self.assertIn("INSERT INTO organization_unit_coverage", criar)
        self.assertIn("ON CONFLICT (unit_id, establishment_unit_id) DO UPDATE", criar)

    def test_remocao_apaga_a_cobertura_antes_das_unidades(self):
        destroy = SOURCE[SOURCE.index("def destroy("):SOURCE.index("def main(")]
        self.assertLess(
            destroy.index("DELETE FROM organization_unit_coverage"),
            destroy.index("DELETE FROM organization_units"),
        )

    def test_relatorio_conta_so_as_campanhas_do_piloto(self):
        """Campanha de teste aberta pela tela na mesma organização não reprova
        o ciclo do piloto (produção, 30/11/2026)."""
        relatorio = SOURCE[SOURCE.index("def report("):SOURCE.index("def destroy(")]
        self.assertIn("id = ANY(%s::uuid[])", relatorio)
        self.assertIn("[CAMPAIGN_BASE, CAMPAIGN_FOLLOW]", relatorio)

    def test_relatorio_reprova_linha_sem_endereco(self):
        relatorio = SOURCE[SOURCE.index("def report("):SOURCE.index("def destroy(")]
        self.assertIn("or inventario_sem_endereco != 0", relatorio)
        self.assertIn("or cobertura_divergente != 0", relatorio)

    def test_a_gerencia_absorve_a_pressao_que_saiu_da_equipe(self):
        """O padrão que só a leitura por função mostra.

        O excesso de demandas das equipes das lojas melhora; o dos gerentes das
        MESMAS lojas não muda. A clareza de papel da subgerência melhora depois
        da matriz de alçadas que a inclui.
        """
        import random
        import statistics

        dimensions = (
            ("mudanca_organizacional", "risk"), ("clareza_papel", "protective"),
            ("reconhecimento", "protective"), ("suporte_social", "protective"),
            ("autonomia", "protective"), ("justica_organizacional", "protective"),
            ("sobrecarga", "risk"), ("subcarga", "risk"), ("assedio", "risk"),
            ("violencia", "risk"), ("relacoes", "risk"), ("isolamento", "risk"),
            ("comunicacao", "risk"),
        )
        alvos = {
            (self.tool.UNIT_ATENDIMENTO, "sobrecarga"): "workload_demand",
            (self.tool.UNIT_GERENTES, "sobrecarga"): "workload_demand",
            (self.tool.UNIT_GERENTES, "reconhecimento"): "work_organization",
            (self.tool.UNIT_SUBGERENTES, "clareza_papel"): "work_organization",
        }

        def scores(campaign, wave):
            rng = random.Random(f"{campaign}|{wave}")
            result = []
            for unit_id, total in self.tool.POPULATION.items():
                collected = {code: [] for code, _ in dimensions}
                for _ in range(total):
                    for code, polarity in dimensions:
                        values = [
                            self.tool.answer_for(
                                rng, {"code": code, "polarity": polarity}, unit_id, wave
                            )
                            for _ in range(3)
                        ]
                        collected[code].append(sum(values) / len(values))
                for code, polarity in dimensions:
                    if (unit_id, code) not in alvos:
                        continue
                    values = collected[code]
                    critical = 2.0 if polarity == "protective" else 4.0
                    favorable = 4.0 if polarity == "protective" else 2.0
                    result.append(self.tool.nr1_compliance.DimensionScore(
                        unit_id=unit_id, dimension_id=code,
                        nr1_factor=alvos[(unit_id, code)], polarity=polarity,
                        cut_favorable=favorable, cut_critical=critical,
                        cohort_size=total, mean_score=sum(values) / total,
                        critical_ratio=sum(
                            value <= critical if polarity == "protective" else value >= critical
                            for value in values
                        ) / total,
                        score_stddev=statistics.stdev(values),
                        consequences=("transtorno_mental",), measure_efficacy="none",
                        exposed_workers=total,
                    ))
            return result

        verdicts = {
            (item.unit_id, item.dimension_id): item.verdict
            for item in self.tool.nr1_effectiveness.compare_campaigns(
                scores(self.tool.CAMPAIGN_BASE, "baseline"),
                scores(self.tool.CAMPAIGN_FOLLOW, "followup"),
            )
        }
        self.assertEqual(verdicts[(self.tool.UNIT_ATENDIMENTO, "sobrecarga")], "effective")
        self.assertEqual(verdicts[(self.tool.UNIT_GERENTES, "sobrecarga")], "no_change")
        self.assertEqual(verdicts[(self.tool.UNIT_GERENTES, "reconhecimento")], "no_change")
        self.assertEqual(verdicts[(self.tool.UNIT_SUBGERENTES, "clareza_papel")], "effective")
