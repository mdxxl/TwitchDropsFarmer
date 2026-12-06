Сюда вы можете поместить файлы своих шрифтов (например: custom-font.woff2, custom-font.ttf, custom-font.woff).

КАК ПОДКЛЮЧИТЬ В index.html:
1. Поместите файл шрифта в эту папку (boost_core/web/fonts/).
2. В файле boost_core/web/index.html в начале блока <style> раскомментируйте или добавьте правило:

@font-face {
  font-family: 'MyFont';
  src: url('/fonts/ваш_шрифт.woff2') format('woff2'),
       url('/fonts/ваш_шрифт.ttf') format('truetype');
  font-weight: normal;
  font-style: normal;
  font-display: swap;
}

3. Замените переменную --font-ui в :root:
  --font-ui: 'MyFont', -apple-system, BlinkMacSystemFont, sans-serif;
