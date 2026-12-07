import express from 'ultimate-express'

import { ModifiedRequest } from '~/common/api/router'

export const asyncHandler =
    (fn: (req: ModifiedRequest, res: express.Response) => Promise<void>) =>
    (req: ModifiedRequest, res: express.Response, next: express.NextFunction): Promise<void> =>
        fn(req, res).catch(next)
