// CJK 字体的 @font-face 声明：每档字重是约 100 条 unicode-range 子集规则，五档合计约 600 kB CSS
// （页面自己的样式只有约 30 kB）。放进入口 CSS 会让这 600 kB 全部阻塞首屏渲染，所以单独成一个
// chunk，由 main.tsx 动态导入：首屏先用 index.css 字体栈里的系统中文字体渲染，声明到达后再换成
// Noto——fontsource 默认 font-display: swap，字体文件本来就是这样换上的，只是不再挡住首屏。
// 只导入实际使用的字重：多导一档就多约 120 kB 声明。
import '@fontsource/noto-sans-sc/400.css';
import '@fontsource/noto-sans-sc/500.css';
import '@fontsource/noto-sans-sc/600.css';
import '@fontsource/noto-serif-sc/400.css';
import '@fontsource/noto-serif-sc/600.css';
