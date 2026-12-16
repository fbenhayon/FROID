/* Estatisticas do site (Umami), 17/11/2026. A contagem de visitas e feita
   pelo /umami/script.js; aqui so os cliques que interessam ao negocio, para
   medir o caminho visita -> contato -> cadastro. Nenhum dado pessoal e
   enviado: so o nome do evento e a pagina onde ele aconteceu.

   15/12/2026, pedido do dono: diagnostico (Sob Medida), kit NR-1 e
   calculadora Psique. Eventos:
     clique-cadastro, clique-entrar    links para o cadastro e o login
     clique-diagnostico                botao "Solicitar diagnostico"
     clique-enviar-diagnostico         envio do formulario com esse assunto
                                       (o clique; nao prova que o e-mail saiu)
     clique-pedir-kit                  link #pedir-kit dentro do site (a janela
                                       aberta e contada por kit-nr1.js)
     clique-calculadora-psique         link #calculadora-psique dentro do site
     chegada-pedir-kit, chegada-calculadora-psique
                                       quem veio de FORA direto por esses links
                                       (e-mail, rede social, anuncio) */
(function () {
  function medir(evento) {
    if (evento && window.umami && typeof window.umami.track === 'function') {
      window.umami.track(evento, { pagina: location.pathname });
    }
  }

  document.addEventListener('click', function (e) {
    var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
    if (!a) return;
    var h = a.getAttribute('href') || '';
    medir(/\/cadastro(?:[\/?#]|$)/.test(h) ? 'clique-cadastro'
      : /\/app\/#\/login|\/login(?:[\/?#]|$)/.test(h) ? 'clique-entrar'
      : /sobre-contato\.html#sob-medida$/.test(h) ? 'clique-diagnostico'
      : /#pedir-kit$/.test(h) ? 'clique-pedir-kit'
      : /#calculadora-psique$/.test(h) ? 'clique-calculadora-psique' : '');
  }, true);

  // Em pt o assunto vem do <select>; em en/es/fr ha um formulario por assunto.
  document.addEventListener('submit', function (e) {
    var form = e.target;
    if (!form || !form.matches || !form.matches('form.form-contato')) return;
    var assunto = form.querySelector('[name="assunto"]');
    if ((assunto && assunto.value === 'sob-medida')
        || /-sob-medida$/.test(form.getAttribute('data-origem') || '')) {
      medir('clique-enviar-diagnostico');
    }
  }, true);

  // Link aberto de fora do site: nao houve clique aqui dentro para contar.
  // Vindo de outra pagina do site, o clique ja foi contado la; recarregar ou
  // voltar tambem nao e nova chegada.
  var chegada = { '#pedir-kit': 'chegada-pedir-kit',
                  '#calculadora-psique': 'chegada-calculadora-psique' }[location.hash];
  var entrada = window.performance && performance.getEntriesByType
    ? performance.getEntriesByType('navigation')[0] : null;
  var deDentro = /^https?:\/\/(?:www\.)?froid\.com\.br(?:[\/:]|$)/.test(document.referrer);
  if (chegada && !deDentro && (!entrada || entrada.type === 'navigate')) medir(chegada);
})();
