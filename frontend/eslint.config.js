import ts from "typescript-eslint";
import hooks from "eslint-plugin-react-hooks";
export default ts.config(...ts.configs.recommended, {
  plugins: { "react-hooks": hooks },
  rules: hooks.configs.recommended.rules,
});
