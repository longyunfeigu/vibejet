import { z } from 'zod';

// 长度上限照搬后端 LoginRequestDTO（backend/application/dto.py）：username 255，password 128。
// 超了后端回 422，所以在表单里先说清楚。
const USERNAME_MAX = 255;
const PASSWORD_MAX = 128;

// 后端按字符（码点）数长度，JS 的 .length 按 UTF-16 码元数——一个 emoji 算 2。
// 用 zod 的 .max() 会把后端收得下的输入挡在表单外，所以按码点数。
function atMost(max: number) {
  return (value: string) => [...value].length <= max;
}

export const loginSchema = z.object({
  username: z
    .string()
    .min(1, '请输入用户名或邮箱')
    .refine(atMost(USERNAME_MAX), `用户名或邮箱最多 ${USERNAME_MAX} 个字符`),
  password: z
    .string()
    .min(1, '请输入密码')
    .refine(atMost(PASSWORD_MAX), `密码最多 ${PASSWORD_MAX} 个字符`),
});

export type LoginInput = z.infer<typeof loginSchema>;
